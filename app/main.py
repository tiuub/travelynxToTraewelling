import json
import logging
import os
import re
import sqlite3
import time
from binascii import Error as BinasciiError
from base64 import urlsafe_b64decode
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from math import atan2, cos, isfinite, radians, sin, sqrt
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote

import requests

from app.dashboard import start_dashboard
from app.retry import MAX_INLINE_RETRY_DELAY, MAX_SYNC_FAILURES, MIN_RATE_LIMIT_DELAY, retry_after_timestamp
from app.stations import journey_station_evas


DEFAULT_CONFIG_PATH = "config/config.json"
DEFAULT_STATE_DB_PATH = "data/state.db"

CATEGORIES = {
    "nationalExpress": ["ICE", "RJX", "TGV", "THA", "ECE", "ExprD"],
    "national": ["IC", "RJ", "IR", "EC", "D", "NJ", "ICD"],
    "regionalExp": ["RE", "IRE"],
    "regional": ["RB", "ag", "BRB", "NWB", "WFB", "SWE"],
    "suburban": ["S"],
}

MISSING_TIME_REPAIR_SECONDS = 5
DEFAULT_STATION_CACHE_TTL_SECONDS = 48 * 60 * 60


@dataclass
class UserConfig:
    name: str
    travelynx_username: str
    travelynx_password: str
    traewelling_token: str
    active: bool
    start_date_epoch: Optional[int]
    default_operator_id: Optional[Any]
    checkin_visibility: int
    checkin_business: int


@dataclass
class AppConfig:
    poll_interval_seconds: int
    request_timeout_seconds: int
    retry_count: int
    users: List[UserConfig]
    operators_url: str
    operators_path: str
    operators_cache_ttl_seconds: int
    station_cache_ttl_seconds: int


class StateStore:
    def __init__(self, db_path: str, station_cache_ttl_seconds: int = DEFAULT_STATION_CACHE_TTL_SECONDS) -> None:
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        self.conn = sqlite3.connect(db_path)
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.station_cache_ttl = timedelta(seconds=station_cache_ttl_seconds)
        self._init_schema()

    def _init_schema(self) -> None:
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS transfers (
                user_name TEXT NOT NULL,
                journey_id INTEGER NOT NULL,
                trip_id INTEGER,
                checkin_id INTEGER,
                transferred_at TEXT NOT NULL,
                PRIMARY KEY (user_name, journey_id)
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS station_cache (
                eva TEXT PRIMARY KEY,
                station_id TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS traewelling_rate_limit (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                retry_not_before REAL NOT NULL
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS import_failures (
                user_name TEXT NOT NULL,
                journey_id INTEGER NOT NULL,
                attempts INTEGER NOT NULL,
                last_failed_at TEXT NOT NULL,
                stage TEXT NOT NULL,
                error TEXT NOT NULL,
                origin TEXT,
                destination TEXT,
                operator_name TEXT,
                operator_id TEXT,
                PRIMARY KEY (user_name, journey_id)
            )
            """
        )
        columns = {row[1] for row in self.conn.execute("PRAGMA table_info(import_failures)")}
        if "diagnostics" not in columns:
            self.conn.execute("ALTER TABLE import_failures ADD COLUMN diagnostics TEXT")
        if "attempts_since_reset" not in columns:
            self.conn.execute(
                "ALTER TABLE import_failures ADD COLUMN attempts_since_reset INTEGER NOT NULL DEFAULT 0"
            )
        if "retry_not_before" not in columns:
            self.conn.execute("ALTER TABLE import_failures ADD COLUMN retry_not_before REAL")
        if "refresh_stations_requested" not in columns:
            self.conn.execute(
                "ALTER TABLE import_failures ADD COLUMN refresh_stations_requested INTEGER NOT NULL DEFAULT 0"
            )
        self.conn.commit()

    def is_transferred(self, user_name: str, journey_id: int) -> bool:
        cur = self.conn.execute(
            "SELECT 1 FROM transfers WHERE user_name = ? AND journey_id = ?",
            (user_name, journey_id),
        )
        return cur.fetchone() is not None

    def is_retry_blocked(self, user_name: str, journey_id: int) -> bool:
        rate_limit = self.conn.execute(
            "SELECT retry_not_before FROM traewelling_rate_limit WHERE id = 1"
        ).fetchone()
        if rate_limit and rate_limit[0] > time.time():
            return True
        row = self.conn.execute(
            "SELECT attempts_since_reset, retry_not_before FROM import_failures "
            "WHERE user_name = ? AND journey_id = ?",
            (user_name, journey_id),
        ).fetchone()
        return bool(row and (
            row[0] >= MAX_SYNC_FAILURES or (row[1] is not None and row[1] > time.time())
        ))

    def mark_transferred(
        self,
        user_name: str,
        journey_id: int,
        trip_id: Optional[int],
        checkin_id: Optional[int],
    ) -> None:
        with self.conn:
            self.conn.execute(
                """
                INSERT OR REPLACE INTO transfers (user_name, journey_id, trip_id, checkin_id, transferred_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (user_name, journey_id, trip_id, checkin_id, datetime.now(timezone.utc).isoformat()),
            )
            self.conn.execute(
                "DELETE FROM import_failures WHERE user_name = ? AND journey_id = ?",
                (user_name, journey_id),
            )

    def record_failure(
        self, user: UserConfig, journey_id: int, stage: str, error: Exception,
        journey: Dict[str, Any], operator_name: Optional[str], operator_id: Optional[Any],
        diagnostics: Optional[Dict[str, Any]] = None,
        retry_not_before: Optional[float] = None,
    ) -> None:
        message = str(error)
        for secret in (user.travelynx_password, user.traewelling_token):
            if secret:
                message = message.replace(secret, "[redacted]")
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO import_failures
                    (user_name, journey_id, attempts, last_failed_at, stage, error,
                     origin, destination, operator_name, operator_id, diagnostics,
                     attempts_since_reset, retry_not_before)
                VALUES (?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                ON CONFLICT(user_name, journey_id) DO UPDATE SET
                    attempts = attempts + 1,
                    last_failed_at = excluded.last_failed_at,
                    stage = excluded.stage,
                    error = excluded.error,
                    origin = excluded.origin,
                    destination = excluded.destination,
                    operator_name = excluded.operator_name,
                    operator_id = excluded.operator_id,
                    diagnostics = excluded.diagnostics,
                    attempts_since_reset = attempts_since_reset + 1,
                    retry_not_before = excluded.retry_not_before
                """,
                (
                    user.name, journey_id, datetime.now(timezone.utc).isoformat(), stage,
                    f"{type(error).__name__}: {message}"[:1000],
                    str(journey.get("from_name") or ""),
                    str(journey.get("to_name") or ""),
                    operator_name, str(operator_id) if operator_id is not None else None,
                    json.dumps(diagnostics, ensure_ascii=False) if diagnostics is not None else None,
                    retry_not_before,
                ),
            )
            if retry_not_before is not None:
                self.conn.execute(
                    """
                    INSERT INTO traewelling_rate_limit (id, retry_not_before) VALUES (1, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        retry_not_before = MAX(retry_not_before, excluded.retry_not_before)
                    """,
                    (retry_not_before,),
                )

    def get_station_id(self, eva: int) -> Optional[str]:
        cur = self.conn.execute(
            "SELECT station_id, updated_at FROM station_cache WHERE eva = ?",
            (str(eva),),
        )
        row = cur.fetchone()
        if row is None:
            return None

        now = datetime.now(timezone.utc)
        try:
            updated_at = datetime.fromisoformat(row[1])
            if updated_at.utcoffset() is None or updated_at > now:
                raise ValueError("timestamp is missing a timezone or is in the future")
        except (TypeError, ValueError) as exc:
            logging.warning("Invalid station cache timestamp eva=%s value=%r error=%s", eva, row[1], exc)
        else:
            if now - updated_at < self.station_cache_ttl:
                return row[0]

        with self.conn:
            self.conn.execute(
                "DELETE FROM station_cache WHERE eva = ? AND station_id = ? AND updated_at = ?",
                (str(eva), row[0], row[1]),
            )
        return None

    def set_station_id(self, eva: int, station_id: str) -> None:
        self.conn.execute(
            """
            INSERT OR REPLACE INTO station_cache (eva, station_id, updated_at)
            VALUES (?, ?, ?)
            """,
            (str(eva), station_id, datetime.now(timezone.utc).isoformat()),
        )
        self.conn.commit()

    def refresh_journey_stations(self, user_name: str, journey_id: int, journey: Dict[str, Any]) -> bool:
        with self.conn:
            requested = self.conn.execute(
                "SELECT 1 FROM import_failures "
                "WHERE user_name = ? AND journey_id = ? AND refresh_stations_requested = 1",
                (user_name, journey_id),
            ).fetchone()
            if requested:
                evas = journey_station_evas(journey)
                self.conn.executemany("DELETE FROM station_cache WHERE eva = ?", ((eva,) for eva in evas))
                logging.info("Refreshing stations user=%s journey_id=%s count=%s", user_name, journey_id, len(evas))
        return requested is not None

    def complete_station_refresh(self, user_name: str, journey_id: int) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE import_failures SET refresh_stations_requested = 0 "
                "WHERE user_name = ? AND journey_id = ?",
                (user_name, journey_id),
            )


class TraewellingRequestError(RuntimeError):
    def __init__(
        self, status_code: int, response_body: str, retry_not_before: Optional[float] = None,
    ) -> None:
        super().__init__(f"HTTP {status_code}: {response_body[:200]}")
        self.status_code = status_code
        self.response_body = response_body
        self.retry_not_before = retry_not_before


class TravelynxClient:
    BASE_URL = "https://travelynx.de"

    def __init__(self, timeout_seconds: int) -> None:
        self.timeout_seconds = timeout_seconds
        self._sessions: Dict[str, requests.Session] = {}

    def _extract_csrf_token(self, html: str) -> Optional[str]:
        # Attribute order can vary, so support both "name ... value" and "value ... name".
        patterns = (
            r'name=["\']csrf_token["\'][^>]*value=["\']([^"\']+)["\']',
            r'value=["\']([^"\']+)["\'][^>]*name=["\']csrf_token["\']',
        )
        for pattern in patterns:
            match = re.search(pattern, html, flags=re.IGNORECASE)
            if match:
                return match.group(1)
        return None

    def _extract_csrf_from_mojolicious_cookie(self, session: requests.Session) -> Optional[str]:
        cookie_value = session.cookies.get("mojolicious")
        if not cookie_value:
            return None

        # Mojolicious signed cookie format is often "<payload>--<signature>".
        payload_part = cookie_value.split("--", 1)[0]

        # Add base64 padding for urlsafe decoding when needed.
        padding = "=" * (-len(payload_part) % 4)
        try:
            decoded = urlsafe_b64decode((payload_part + padding).encode("utf-8")).decode("utf-8")
            maybe_json = json.loads(decoded)
            token = maybe_json.get("csrf_token")
            if isinstance(token, str) and token:
                return token
        except (BinasciiError, UnicodeDecodeError, json.JSONDecodeError):
            return None

        return None

    def _build_login_payload(self, session: requests.Session, user: UserConfig, login_html: str) -> Dict[str, str]:
        csrf_token = self._extract_csrf_token(login_html)
        if not csrf_token:
            csrf_token = self._extract_csrf_from_mojolicious_cookie(session)
        if not csrf_token:
            raise RuntimeError("Travelynx login failed: csrf token missing on login page")

        return {
            "user": user.travelynx_username,
            "password": user.travelynx_password,
            "action": "login",
            "csrf_token": csrf_token,
        }

    def _submit_login(self, session: requests.Session, user: UserConfig) -> requests.Response:
        login_url = f"{self.BASE_URL}/login"
        login_page = session.get(login_url, timeout=self.timeout_seconds)
        login_page.raise_for_status()
        payload = self._build_login_payload(session, user, login_page.text)
        return session.post(
            login_url,
            data=payload,
            headers={
                "Origin": self.BASE_URL,
                "Referer": login_url,
            },
            timeout=self.timeout_seconds,
        )

    def _is_authenticated_session(self, session: requests.Session) -> bool:
        probe = session.get(f"{self.BASE_URL}/history.json", timeout=self.timeout_seconds)
        if probe.status_code != 200:
            return False

        try:
            payload = probe.json()
        except ValueError:
            return False

        return isinstance(payload, list)

    def _build_authenticated_session(self, user: UserConfig) -> requests.Session:
        session = requests.Session()
        session.headers.update({"User-Agent": "travelynx-to-traewelling-sync/1.0"})

        login_response = self._submit_login(session, user)
        if login_response.status_code == 400:
            # Retry once with a freshly fetched login form/token if the first token was stale.
            login_response = self._submit_login(session, user)
        login_response.raise_for_status()

        if not self._is_authenticated_session(session):
            raise RuntimeError("Travelynx login failed: authenticated probe request did not succeed")

        return session

    def _get_authenticated_session(self, user: UserConfig) -> requests.Session:
        session = self._sessions.get(user.name)
        if session is None:
            session = self._build_authenticated_session(user)
            self._sessions[user.name] = session
        return session

    def _get_json(self, user: UserConfig, path: str) -> Any:
        session = self._get_authenticated_session(user)
        response = session.get(f"{self.BASE_URL}{path}", timeout=self.timeout_seconds)

        # Session may expire; recreate once and retry.
        if response.status_code in (401, 403):
            session = self._build_authenticated_session(user)
            self._sessions[user.name] = session
            response = session.get(f"{self.BASE_URL}{path}", timeout=self.timeout_seconds)

        response.raise_for_status()
        try:
            return response.json()
        except ValueError:
            # Some auth failures can return HTML with status 200; refresh session once.
            session = self._build_authenticated_session(user)
            self._sessions[user.name] = session
            retry_response = session.get(f"{self.BASE_URL}{path}", timeout=self.timeout_seconds)
            retry_response.raise_for_status()
            return retry_response.json()

    def get_history(self, user: UserConfig) -> List[Dict[str, Any]]:
        payload = self._get_json(user, "/history.json")
        if not isinstance(payload, list):
            raise ValueError("Travelynx history endpoint did not return a list")
        logging.info("Fetched history for user=%s count=%s", user.name, len(payload))
        return payload

    def get_journey(self, user: UserConfig, journey_id: int) -> Dict[str, Any]:
        payload = self._get_json(user, f"/journey/{journey_id}.json")
        if not isinstance(payload, dict):
            raise ValueError("Travelynx journey endpoint did not return an object")
        return payload


class TraewellingClient:
    BASE_URL = "https://traewelling.de/api/v1"
    USER_AGENT = "travelynxToTraewelling/1.0 (https://github.com/tiuub/travelynxToTraewelling; tiuub.de)"

    def __init__(
        self,
        timeout_seconds: int,
        retry_count: int,
        operators_url: str,
        operators_path: str,
        operators_cache_ttl_seconds: int = 86400,
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self.retry_count = retry_count
        self.operators_url = operators_url
        self.operators_path = operators_path
        self.operators_cache_ttl_seconds = operators_cache_ttl_seconds
        self._operators_cache: Optional[List[Dict[str, Any]]] = None
        self._operators_cache_time: float = 0.0
        self._operator_query_cache: Dict[str, Tuple[List[Dict[str, Any]], float]] = {}

    def _headers(self, user: UserConfig) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {user.traewelling_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": self.USER_AGENT,
        }

    def _request_with_retry(
        self, send: Callable[..., requests.Response], user: UserConfig, url: str, **kwargs: Any,
    ) -> requests.Response:
        for attempt in range(1, self.retry_count + 1):
            try:
                response = send(url, headers=self._headers(user), timeout=self.timeout_seconds, **kwargs)
            except (requests.ConnectionError, requests.Timeout) as exc:
                logging.warning("Request failed for user=%s attempt=%s error=%s", user.name, attempt, exc)
                if attempt >= self.retry_count:
                    raise
                time.sleep(min(2 * attempt, MAX_INLINE_RETRY_DELAY))
                continue

            if response.status_code != 429:
                return response
            logging.warning("Rate limited for user=%s attempt=%s", user.name, attempt)
            now = time.time()
            retry_not_before = max(
                now + MIN_RATE_LIMIT_DELAY,
                retry_after_timestamp(response.headers.get("Retry-After"), now, MIN_RATE_LIMIT_DELAY),
            )
            raise TraewellingRequestError(response.status_code, response.text, retry_not_before)

        raise RuntimeError("retry_count must be at least 1")

    def _post_with_retry(self, user: UserConfig, endpoint: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        response = self._request_with_retry(
            requests.post, user, f"{self.BASE_URL}/{endpoint}", data=json.dumps(payload),
        )
        if 200 <= response.status_code < 300:
            if response.text.strip():
                return response.json()
            return {}
        logging.warning(
            "POST %s failed for user=%s status=%s body=%s",
            endpoint, user.name, response.status_code, response.text[:500],
        )
        raise TraewellingRequestError(response.status_code, response.text)

    def create_trip(self, user: UserConfig, payload: Dict[str, Any]) -> int:
        response = self._post_with_retry(user, "trips", payload)
        trip_id: Optional[int] = None

        if isinstance(response.get("data"), dict) and isinstance(response["data"].get("id"), int):
            trip_id = response["data"]["id"]
        elif isinstance(response.get("id"), int):
            trip_id = response["id"]

        if trip_id is None:
            raise ValueError(f"Could not read trip id from response: {response}")
        logging.info("Created trip for user=%s trip_id=%s", user.name, trip_id)
        return trip_id

    def create_checkin(self, user: UserConfig, payload: Dict[str, Any]) -> Optional[int]:
        response = self._post_with_retry(user, "trains/checkin", payload)

        if isinstance(response.get("data"), dict) and isinstance(response["data"].get("status"), dict) and isinstance(response["data"]["status"].get("id"), int):
            return response["data"]["status"]["id"]
        if isinstance(response.get("data"), dict) and isinstance(response["data"].get("id"), int):
            return response["data"]["id"]
        if isinstance(response.get("id"), int):
            return response["id"]
        return None

    @staticmethod
    def _candidate_matches_eva(candidate: Dict[str, Any], eva: Optional[int]) -> bool:
        if eva is None:
            return False

        eva_text = str(eva)
        if str(candidate.get("ibnr") or "") == eva_text:
            return True

        # Träwelling no longer exposes IBNR/EVA as a top-level field for every station,
        # but it is still embedded in ifopt/motis identifiers such as "de:16073:8010309".
        for identifier in candidate.get("identifiers", []) or []:
            identifier_value = str(identifier.get("identifier") or "")
            if not identifier_value:
                continue
            if identifier_value == eva_text:
                return True
            if eva_text in re.split(r"[^0-9]+", identifier_value):
                return True

        return False

    @staticmethod
    def _candidate_has_ril100(candidate: Dict[str, Any]) -> bool:
        if candidate.get("rilIdentifier"):
            return True
        for identifier in candidate.get("identifiers", []) or []:
            if str(identifier.get("type") or "") == "de_db_ril100" and identifier.get("identifier"):
                return True
        return False

    def _score_station_candidate(
        self,
        candidate: Dict[str, Any],
        station_name: str,
        eva: Optional[int] = None,
    ) -> int:
        def normalize(value: str) -> str:
            return re.sub(r"[^a-z0-9]+", "", value.casefold())

        needle = normalize(station_name)
        candidate_name = str(candidate.get("name") or "")
        normalized_candidate_name = normalize(candidate_name)

        score = 0

        # An EVA/IBNR match is by far the strongest signal, a RIL100 identifier marks
        # "real" DB stations and is used as the secondary criterion.
        if self._candidate_matches_eva(candidate, eva):
            score += 1000
        if self._candidate_has_ril100(candidate):
            score += 200

        if normalized_candidate_name == needle:
            score += 100
        elif normalized_candidate_name.startswith(needle) or needle.startswith(normalized_candidate_name):
            score += 60
        elif needle and needle in normalized_candidate_name:
            score += 40

        for identifier in candidate.get("identifiers", []) or []:
            identifier_name = str(identifier.get("name") or "")
            normalized_identifier_name = normalize(identifier_name)

            if normalized_identifier_name == needle:
                score += 20
            elif needle and needle in normalized_identifier_name:
                score += 10

        return score

    def _search_stations_by_name(self, user: UserConfig, query: str) -> List[Dict[str, Any]]:
        candidates: List[Dict[str, Any]] = []

        try:
            response = self._request_with_retry(
                requests.get, user,
                f"{self.BASE_URL}/stations",
                params={"query": query, "limit": 50},
            )
            if response.status_code < 400:
                payload = response.json()
                if isinstance(payload, dict) and isinstance(payload.get("data"), list):
                    candidates = payload["data"]
            else:
                logging.debug("Station search failed query=%s status=%s", query, response.status_code)
        except (TraewellingRequestError, requests.ConnectionError, requests.Timeout):
            raise
        except Exception as exc:  # noqa: BLE001
            logging.warning("Station search errored query=%s error=%s", query, exc)

        if candidates:
            return candidates

        # Fallback for when the search endpoint is unavailable.
        try:
            response = self._request_with_retry(
                requests.get, user,
                f"{self.BASE_URL}/trains/station/autocomplete/{quote(query)}",
            )
            if response.status_code >= 400:
                logging.warning("Station autocomplete failed query=%s status=%s", query, response.status_code)
                return []
            payload = response.json()
            if isinstance(payload, dict) and isinstance(payload.get("data"), list):
                return payload["data"]
        except (TraewellingRequestError, requests.ConnectionError, requests.Timeout):
            raise
        except Exception as exc:  # noqa: BLE001
            logging.warning("Station autocomplete errored query=%s error=%s", query, exc)

        return []

    def _search_stations_by_bbox(
        self,
        user: UserConfig,
        latitude: float,
        longitude: float,
        delta: float = 0.05,
    ) -> List[Dict[str, Any]]:
        params = {
            "min_lat": round(latitude - delta, 6),
            "max_lat": round(latitude + delta, 6),
            "min_lon": round(longitude - delta, 6),
            "max_lon": round(longitude + delta, 6),
            "limit": 1000,
            "withIdentifiers": "true",
        }
        try:
            response = self._request_with_retry(
                requests.get, user,
                f"{self.BASE_URL}/stations",
                params=params,
            )
            if response.status_code >= 400:
                logging.warning(
                    "Station bbox lookup failed lat=%s lon=%s status=%s",
                    latitude,
                    longitude,
                    response.status_code,
                )
                return []
            payload = response.json()
            if isinstance(payload, dict) and isinstance(payload.get("data"), list):
                return payload["data"]
        except (TraewellingRequestError, requests.ConnectionError, requests.Timeout):
            raise
        except Exception as exc:  # noqa: BLE001
            logging.warning("Station bbox lookup errored lat=%s lon=%s error=%s", latitude, longitude, exc)

        return []

    def _pick_eva_match(
        self,
        candidates: List[Dict[str, Any]],
        station_name: str,
        eva: int,
    ) -> Optional[Dict[str, Any]]:
        matches = [c for c in candidates if self._candidate_matches_eva(c, eva)]
        if not matches:
            return None
        return max(matches, key=lambda c: self._score_station_candidate(c, station_name, eva))

    @staticmethod
    def _distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
        radius_km = 6371.0
        phi1, phi2 = radians(lat1), radians(lat2)
        d_phi = radians(lat2 - lat1)
        d_lambda = radians(lon2 - lon1)
        a = sin(d_phi / 2) ** 2 + cos(phi1) * cos(phi2) * sin(d_lambda / 2) ** 2
        return 2 * radius_km * atan2(sqrt(a), sqrt(1 - a))

    def _pick_geo_name_match(
        self,
        candidates: List[Dict[str, Any]],
        station_name: str,
        latitude: float,
        longitude: float,
        max_distance_km: float = 1.0,
    ) -> Optional[Dict[str, Any]]:
        def normalize(value: str) -> str:
            return re.sub(r"[^a-z0-9]+", "", value.casefold())

        needle = normalize(station_name)
        if not needle:
            return None

        nearby: List[Tuple[float, Dict[str, Any]]] = []
        for candidate in candidates:
            if normalize(str(candidate.get("name") or "")) != needle:
                continue
            lat = _to_float(candidate.get("latitude"))
            lon = _to_float(candidate.get("longitude"))
            if lat is None or lon is None:
                continue
            distance = self._distance_km(latitude, longitude, lat, lon)
            if distance <= max_distance_km:
                nearby.append((distance, candidate))

        if not nearby:
            return None
        # Prefer real DB stations (RIL100) over nearby duplicates, then the closest one.
        return min(
            nearby,
            key=lambda pair: (0 if self._candidate_has_ril100(pair[1]) else 1, pair[0]),
        )[1]

    def _pick_parent_station_match(
        self,
        candidates: List[Dict[str, Any]],
        station_name: str,
        latitude: float,
        longitude: float,
        max_distance_km: float = 1.5,
    ) -> Optional[Dict[str, Any]]:
        # Last resort for stations such as "Berlin Hbf (S-Bahn)" that have their own EVA
        # but are not modelled as a separate station in Träwelling: fall back to the
        # nearby "parent" station (e.g. "Berlin Hbf"), preferring RIL100 stations whose
        # name is contained in (or contains) the requested name, then the closest one.
        def normalize(value: str) -> str:
            return re.sub(r"[^a-z0-9]+", "", value.casefold())

        needle = normalize(station_name)
        if not needle:
            return None

        nearby: List[Tuple[int, float, Dict[str, Any]]] = []
        for candidate in candidates:
            candidate_name = normalize(str(candidate.get("name") or ""))
            if not candidate_name:
                continue
            if not (candidate_name in needle or needle in candidate_name):
                continue
            lat = _to_float(candidate.get("latitude"))
            lon = _to_float(candidate.get("longitude"))
            if lat is None or lon is None:
                continue
            distance = self._distance_km(latitude, longitude, lat, lon)
            if distance <= max_distance_km:
                has_ril100 = 0 if self._candidate_has_ril100(candidate) else 1
                nearby.append((has_ril100, distance, candidate))

        if not nearby:
            return None
        return min(nearby, key=lambda item: (item[0], item[1]))[2]

    def get_station_by_name(
        self,
        user: UserConfig,
        station_name: str,
        eva: Optional[int] = None,
        latitude: Optional[float] = None,
        longitude: Optional[float] = None,
    ) -> Optional[str]:
        query = station_name.strip()

        candidates = self._search_stations_by_name(user, query) if query else []

        if eva is None:
            if not candidates:
                return None
            best_candidate = max(
                candidates,
                key=lambda candidate: self._score_station_candidate(candidate, query, eva),
            )
            source = "name"
        else:
            best_candidate = self._pick_eva_match(candidates, query, eva)
            source = "name"

            # A station is only trusted when its EVA matches; otherwise search the
            # geographic neighbourhood reported by travelynx and match by EVA there.
            bbox_candidates: List[Dict[str, Any]] = []
            if best_candidate is None and latitude is not None and longitude is not None:
                bbox_candidates = self._search_stations_by_bbox(user, latitude, longitude)
                best_candidate = self._pick_eva_match(bbox_candidates, query, eva)
                source = "bbox"

                # Some Träwelling stations carry no EVA at all. For those, fall back to
                # an exact name match within a very small radius of the travelynx position.
                if best_candidate is None:
                    best_candidate = self._pick_geo_name_match(
                        bbox_candidates or candidates,
                        query,
                        latitude,
                        longitude,
                    )
                    source = "geo_name"

                # Some EVAs (e.g. the suburban-only EVA of a larger station, such as
                # "Berlin Hbf (S-Bahn)") have no matching station in Träwelling at all.
                # Fall back to the nearest station whose name overlaps, such as the
                # parent "Berlin Hbf".
                if best_candidate is None:
                    best_candidate = self._pick_parent_station_match(
                        bbox_candidates or candidates,
                        query,
                        latitude,
                        longitude,
                    )
                    source = "parent_station"

            if best_candidate is None:
                logging.warning(
                    "Could not resolve station with matching EVA query=%s eva=%s lat=%s lon=%s",
                    query,
                    eva,
                    latitude,
                    longitude,
                )
                return None

        station_id = best_candidate.get("id")
        if station_id is None:
            return None

        logging.info(
            "Resolved station query=%s eva=%s source=%s candidate=%s station_id=%s",
            query,
            eva,
            source,
            best_candidate.get("name"),
            station_id,
        )
        return str(station_id)

    def get_operators(self, user: UserConfig) -> List[Dict[str, Any]]:
        if self._operators_cache is not None:
            age_seconds = time.time() - self._operators_cache_time
            if age_seconds < self.operators_cache_ttl_seconds:
                logging.debug(
                    "Using cached operators count=%s age=%ss ttl=%ss",
                    len(self._operators_cache),
                    int(age_seconds),
                    self.operators_cache_ttl_seconds,
                )
                return self._operators_cache

            logging.info(
                "Operators cache expired age=%ss ttl=%ss, refreshing",
                int(age_seconds),
                self.operators_cache_ttl_seconds,
            )

        if os.path.exists(self.operators_path):
            logging.info("Loading operators from file path=%s", self.operators_path)
            try:
                with open(self.operators_path, "r", encoding="utf-8") as f:
                    payload = json.load(f)
                if isinstance(payload, list):
                    self._operators_cache = payload
                elif isinstance(payload, dict) and isinstance(payload.get("data"), list):
                    self._operators_cache = payload["data"]
                else:
                    self._operators_cache = []

                self._operators_cache_time = time.time()
                logging.info(
                    "Loaded operators from file path=%s count=%s cached_for=%ss",
                    self.operators_path,
                    len(self._operators_cache),
                    self.operators_cache_ttl_seconds,
                )
                return self._operators_cache
            except Exception as exc:  # noqa: BLE001
                logging.warning("Could not read operators file path=%s error=%s", self.operators_path, exc)

        operators: List[Dict[str, Any]] = []
        url: Optional[str] = self.operators_url
        started = time.time()
        pages = 0
        logging.info("Fetching operators from API url=%s (this may take a moment)", self.operators_url)
        try:
            # The operators endpoint is cursor paginated (25 per page), so follow links.next.
            while url:
                response = self._request_with_retry(requests.get, user, url)
                response.raise_for_status()
                payload = response.json()
                if isinstance(payload, dict) and isinstance(payload.get("data"), list):
                    operators.extend(payload["data"])
                    next_url = (payload.get("links") or {}).get("next")
                    url = next_url if isinstance(next_url, str) and next_url else None
                elif isinstance(payload, list):
                    operators.extend(payload)
                    url = None
                else:
                    url = None

                pages += 1
                if pages % 20 == 0:
                    logging.info("Fetching operators progress pages=%s count=%s", pages, len(operators))

            self._operators_cache = operators
            self._operators_cache_time = time.time()
            logging.info(
                "Fetched operators from API count=%s pages=%s duration=%.1fs cached_for=%ss",
                len(operators),
                pages,
                time.time() - started,
                self.operators_cache_ttl_seconds,
            )
        except (TraewellingRequestError, requests.ConnectionError, requests.Timeout):
            raise
        except Exception as exc:  # noqa: BLE001
            logging.warning("Could not load operators list: %s", exc)
            self._operators_cache = operators
            self._operators_cache_time = time.time()

        return self._operators_cache

    def search_operators(self, user: UserConfig, operator_name: str) -> List[Dict[str, Any]]:
        query = operator_name.strip()
        if len(query) < 2:
            return []

        cache_key = query.casefold()
        cached = self._operator_query_cache.get(cache_key)
        if cached is not None:
            cached_results, cached_at = cached
            if time.time() - cached_at < self.operators_cache_ttl_seconds:
                logging.debug("Using cached operator query query=%s count=%s", query, len(cached_results))
                return cached_results

        results: List[Dict[str, Any]] = []
        url: Optional[str] = self.operators_url
        params: Optional[Dict[str, Any]] = {"query": query}
        started = time.time()
        logging.info("Operator lookup start query=%s", query)
        try:
            while url:
                response = self._request_with_retry(requests.get, user, url, params=params)
                response.raise_for_status()
                payload = response.json()
                if isinstance(payload, dict) and isinstance(payload.get("data"), list):
                    results.extend(payload["data"])
                    next_url = (payload.get("links") or {}).get("next")
                    url = next_url if isinstance(next_url, str) and next_url else None
                    # The cursor URL already carries the query parameter.
                    params = None
                elif isinstance(payload, list):
                    results.extend(payload)
                    url = None
                else:
                    url = None

            self._operator_query_cache[cache_key] = (results, time.time())
            logging.info(
                "Operator lookup done query=%s count=%s duration=%.1fs cached_for=%ss",
                query,
                len(results),
                time.time() - started,
                self.operators_cache_ttl_seconds,
            )
        except (TraewellingRequestError, requests.ConnectionError, requests.Timeout):
            raise
        except Exception as exc:  # noqa: BLE001
            logging.warning("Operator lookup failed query=%s error=%s", query, exc)
            return []

        return results

    def resolve_operator(
        self,
        user: UserConfig,
        operator_name: Optional[str],
        default_operator_id: Optional[Any],
    ) -> Optional[str]:
        # Prefer a targeted server-side query; only fall back to the (expensive)
        # full operator list when the API query yields nothing usable.
        if operator_name:
            matched = resolve_operator_id(operator_name, self.search_operators(user, operator_name), None)
            if matched is not None:
                return matched

            matched = resolve_operator_id(operator_name, self.get_operators(user), None)
            if matched is not None:
                return matched

        return str(default_operator_id) if default_operator_id is not None else None


def parse_iso_datetime_to_epoch(value: Optional[str]) -> Optional[int]:
    if not value:
        return None

    fixed = value.replace("Z", "+00:00")
    return int(datetime.fromisoformat(fixed).timestamp())


def convert_time_from_epoch(value: Any) -> Optional[str]:
    if value in (None, 0, "0", "0.0", "0.000000"):
        return None

    epoch = int(float(value))
    dt = datetime.fromtimestamp(epoch, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def determine_category(train_type: str) -> str:
    if not train_type:
        return "regional"

    for category, values in CATEGORIES.items():
        if train_type in values:
            return category

    if train_type.startswith("S"):
        return "suburban"
    return "regional"


def resolve_operator_id(
    operator_name: Optional[str],
    operators: List[Dict[str, Any]],
    default_operator_id: Optional[Any],
) -> Optional[str]:
    def operator_reference(operator: Dict[str, Any]) -> Optional[str]:
        # The API prefers the stable UUID; the numeric "id" is a deprecated legacy id.
        uuid_value = operator.get("uuid")
        if isinstance(uuid_value, str) and uuid_value.strip():
            return uuid_value.strip()
        legacy_id = operator.get("id")
        if isinstance(legacy_id, int):
            return str(legacy_id)
        return None

    if operator_name:
        def normalize(value: str) -> str:
            return re.sub(r"[^a-z0-9]+", "", value.casefold())

        needle_raw = operator_name.strip()
        needle = needle_raw.casefold()
        needle_norm = normalize(needle_raw)

        best_operator_id: Optional[str] = None
        best_score = -1

        for operator in operators:
            maybe_id = operator_reference(operator)
            if maybe_id is None:
                continue

            name_raw = str(operator.get("name") or "").strip()
            identifier_raw = str(operator.get("identifier") or "").strip()
            name = name_raw.casefold()
            identifier = identifier_raw.casefold()
            name_norm = normalize(name_raw)
            identifier_norm = normalize(identifier_raw)

            score = 0

            if needle and (needle == name or needle == identifier):
                score += 240
            elif needle and (needle in name or needle in identifier):
                score += 120

            if needle_norm and (needle_norm == name_norm or needle_norm == identifier_norm):
                score += 180
            elif needle_norm and (needle_norm in name_norm or needle_norm in identifier_norm):
                score += 90

            # Prefer records with a stable top-level identifier.
            if identifier_raw:
                score += 20

            for nested in operator.get("identifiers", []) or []:
                nested_type = str(nested.get("type") or "").casefold()
                nested_identifier_raw = str(nested.get("identifier") or "").strip()
                nested_name_raw = str(nested.get("name") or "").strip()
                nested_identifier = nested_identifier_raw.casefold()
                nested_name = nested_name_raw.casefold()
                nested_identifier_norm = normalize(nested_identifier_raw)
                nested_name_norm = normalize(nested_name_raw)

                # Prefer hafas identifiers in general.
                if nested_type == "hafas" and nested_identifier_raw:
                    score += 40

                if needle and (needle == nested_identifier or needle == nested_name):
                    score += 220
                    if nested_type == "hafas":
                        score += 60
                elif needle and (needle in nested_identifier or needle in nested_name):
                    score += 110
                    if nested_type == "hafas":
                        score += 30

                if needle_norm and (needle_norm == nested_identifier_norm or needle_norm == nested_name_norm):
                    score += 150
                elif needle_norm and (needle_norm in nested_identifier_norm or needle_norm in nested_name_norm):
                    score += 75

            if score > best_score:
                best_score = score
                best_operator_id = maybe_id

        if best_operator_id is not None and best_score > 0:
            logging.info(
                "Resolved operator by best-fit operator_name=%s operator_id=%s score=%s",
                operator_name,
                best_operator_id,
                best_score,
            )
            return best_operator_id
    return str(default_operator_id) if default_operator_id is not None else None


def find_route_indices(journey: Dict[str, Any]) -> Tuple[int, int]:
    route = journey.get("route") or []
    if not route:
        raise ValueError("Journey has no route")

    dep_index = journey.get("route_dep_index")
    arr_index = journey.get("route_arr_index")

    if isinstance(dep_index, int) and isinstance(arr_index, int):
        return dep_index, arr_index

    from_eva = journey.get("from_eva")
    to_eva = journey.get("to_eva")

    dep_fallback = 0
    arr_fallback = len(route) - 1

    for idx, stop in enumerate(route):
        if not isinstance(stop, list) or len(stop) < 2:
            continue
        eva = stop[1]
        if from_eva is not None and str(eva) == str(from_eva):
            dep_fallback = idx
            break

    for idx in range(dep_fallback, len(route)):
        stop = route[idx]
        if not isinstance(stop, list) or len(stop) < 2:
            continue
        eva = stop[1]
        if to_eva is not None and str(eva) == str(to_eva):
            arr_fallback = idx
            break

    return dep_fallback, arr_fallback


def get_stop_meta(route_stop: Any) -> Dict[str, Any]:
    if isinstance(route_stop, list) and len(route_stop) >= 3 and isinstance(route_stop[2], dict):
        return route_stop[2]
    return {}


def _to_float(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def get_stop_coordinates(route_stop: Any) -> Tuple[Optional[float], Optional[float]]:
    meta = get_stop_meta(route_stop)
    return _to_float(meta.get("lat")), _to_float(meta.get("lon"))


def get_latlon(journey: Dict[str, Any], key: str) -> Tuple[Optional[float], Optional[float]]:
    value = journey.get(key)
    if isinstance(value, (list, tuple)) and len(value) >= 2:
        return _to_float(value[0]), _to_float(value[1])
    return None, None


def _parse_epoch_value(value: Any) -> Optional[int]:
    if value in (None, 0, "0", "0.0", "0.000000"):
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _get_route_time(meta: Dict[str, Any], keys: List[str]) -> Optional[int]:
    candidates = [meta.get(key) for key in keys]
    for value in candidates:
        parsed = _parse_epoch_value(value)
        if parsed is not None:
            return parsed
    return None


def build_route_times(route: List[Any], journey: Dict[str, Any]) -> Optional[List[Dict[str, Optional[int]]]]:
    if len(route) < 2:
        return None

    result: List[Dict[str, Optional[int]]] = []

    for idx, stop in enumerate(route):
        meta = get_stop_meta(stop)
        arr_real = _get_route_time(meta, ["ret_arr", "ret_arr_ts", "rt_arr", "rt_arr_ts"])
        arr_planned = _get_route_time(meta, ["sched_arr", "sched_arr_ts"])
        dep_real = _get_route_time(meta, ["ret_dep", "ret_dep_ts", "rt_dep", "rt_dep_ts"])
        dep_planned = _get_route_time(meta, ["sched_dep", "sched_dep_ts"])

        arr_effective = arr_real if arr_real is not None else arr_planned
        dep_effective = dep_real if dep_real is not None else dep_planned

        if idx == 0:
            if dep_effective is None:
                dep_real = _parse_epoch_value(journey.get("rt_dep")) or _parse_epoch_value(journey.get("rt_dep_ts"))
                dep_planned = _parse_epoch_value(journey.get("sched_dep")) or _parse_epoch_value(journey.get("sched_dep_ts"))
                dep_effective = dep_real if dep_real is not None else dep_planned
            if dep_effective is None:
                return None
        elif idx == len(route) - 1:
            if arr_effective is None:
                arr_real = _parse_epoch_value(journey.get("rt_arr")) or _parse_epoch_value(journey.get("rt_arr_ts"))
                arr_planned = _parse_epoch_value(journey.get("sched_arr")) or _parse_epoch_value(journey.get("sched_arr_ts"))
                arr_effective = arr_real if arr_real is not None else arr_planned
            if arr_effective is None:
                return None
        else:
            if arr_effective is None and dep_effective is None:
                return None
            if arr_effective is None and dep_effective is not None:
                repaired = dep_effective + MISSING_TIME_REPAIR_SECONDS
                arr_effective = repaired
                if arr_real is None:
                    arr_real = repaired
                if arr_planned is None:
                    arr_planned = repaired
            if dep_effective is None and arr_effective is not None:
                repaired = arr_effective + MISSING_TIME_REPAIR_SECONDS
                dep_effective = repaired
                if dep_real is None:
                    dep_real = repaired
                if dep_planned is None:
                    dep_planned = repaired

        result.append(
            {
                "arrival_planned": arr_planned,
                "arrival_real": arr_real,
                "departure_planned": dep_planned,
                "departure_real": dep_real,
            }
        )

    return result


def get_journey_final_arrival_epoch(journey: Dict[str, Any]) -> Optional[int]:
    route = journey.get("route") or []
    last_stop = route[-1] if route else None
    last_meta = get_stop_meta(last_stop)

    # Prefer realtime final arrival when available, otherwise planned arrival.
    candidates = [
        last_meta.get("rt_arr"),
        last_meta.get("rt_arr_ts"),
        last_meta.get("sched_arr"),
        last_meta.get("sched_arr_ts"),
        journey.get("rt_arr_ts"),
        journey.get("rt_arr"),
        journey.get("sched_arr_ts"),
        journey.get("sched_arr"),
    ]

    for value in candidates:
        if value in (None, 0, "0", "0.0", "0.000000"):
            continue
        try:
            return int(float(value))
        except (TypeError, ValueError):
            continue

    return None


def resolve_station_id(
    store: StateStore,
    traewelling_client: TraewellingClient,
    user: UserConfig,
    eva: Optional[int],
    station_name: Optional[str] = None,
    latitude: Optional[float] = None,
    longitude: Optional[float] = None,
) -> Optional[str]:
    if eva is None:
        if station_name:
            return traewelling_client.get_station_by_name(user, station_name)
        return None

    cached = store.get_station_id(eva)
    if cached:
        return cached

    if not station_name and latitude is None:
        logging.warning("Cannot resolve station without name or coordinates eva=%s", eva)
        return None

    station_id = traewelling_client.get_station_by_name(
        user,
        station_name or "",
        eva,
        latitude,
        longitude,
    )
    if station_id:
        store.set_station_id(eva, station_id)
    return station_id


def build_trip_payload(
    journey: Dict[str, Any],
    station_origin_id: str,
    station_destination_id: str,
    origin_departure_planned: Optional[str],
    origin_departure_real: Optional[str],
    destination_arrival_planned: Optional[str],
    destination_arrival_real: Optional[str],
    operator_id: Optional[str],
    category: str,
    stopovers: List[Dict[str, Any]],
) -> Dict[str, Any]:
    line_no = str(journey.get("no") or "").strip()
    train_type = str(journey.get("type") or "").strip()
    line = str(journey.get("line") or "").strip()
    if line and line.isdigit() and train_type:
        line_name = f"{train_type} {line}"
    elif line:
        line_name = line
    else:
        line_name = f"{train_type} {line_no}".strip() if train_type or line_no else "Unknown"

    payload = {
        "lineName": line_name,
        "originId": station_origin_id,
        "originDeparturePlanned": origin_departure_planned,
        "originDepartureReal": origin_departure_real,
        "destinationId": station_destination_id,
        "destinationArrivalPlanned": destination_arrival_planned,
        "destinationArrivalReal": destination_arrival_real,
        "operatorId": operator_id,
        "category": category,
        "stopovers": stopovers,
    }
    journey_number: Optional[float] = None
    if re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", line_no):
        try:
            journey_number = float(line_no) if "." in line_no or "e" in line_no.lower() else int(line_no)
        except ValueError:
            pass
    if journey_number is not None and journey_number >= 1 and (
        isinstance(journey_number, int) or isfinite(journey_number)
    ):
        payload["journeyNumber"] = journey_number
    elif journey.get("no") is not None and journey.get("no") != "":
        logging.warning("Omitting invalid journey number: %r", journey["no"])
    return payload


def build_checkin_payload(
    user: UserConfig,
    journey_id: int,
    line_name: str,
    start_station_id: str,
    destination_station_id: str,
    departure: Optional[str],
    arrival: Optional[str],
    trip_id: int,
) -> Dict[str, Any]:
    return {
        "toot": False,
        "chainPost": False,
        "visibility": user.checkin_visibility,
        "business": user.checkin_business,
        "ibnr": False,
        "tripId": str(trip_id),
        "lineName": line_name,
        "start": start_station_id,
        "destination": destination_station_id,
        "departure": departure,
        "arrival": arrival,
        "force": False,
        "eventId": None,
        "body": "imported from Travelynx (https://travelynx.de/journey/{})".format(journey_id) ,
        "with": [],
    }


def load_config(config_path: str) -> AppConfig:
    with open(config_path, "r", encoding="utf-8") as f:
        raw = json.load(f)

    config_dir = os.path.dirname(config_path) or "."
    operators_path = raw.get("traewelling", {}).get("operators_path")
    if not operators_path:
        operators_path = os.path.join(config_dir, "operators.json")
    elif not os.path.isabs(operators_path):
        operators_path = os.path.join(config_dir, operators_path)

    global_start_epoch = parse_iso_datetime_to_epoch(raw.get("start_date"))
    users: List[UserConfig] = []

    for user in raw.get("users", []):
        user_start_epoch = parse_iso_datetime_to_epoch(user.get("start_date"))
        users.append(
            UserConfig(
                name=user["name"],
                travelynx_username=user["travelynx_username"],
                travelynx_password=user["travelynx_password"],
                traewelling_token=user["traewelling_token"],
                active=user.get("active", True),
                start_date_epoch=user_start_epoch if user_start_epoch is not None else global_start_epoch,
                default_operator_id=user.get("default_operator_id"),
                checkin_visibility=int(user.get("checkin_visibility", 0)),
                checkin_business=int(user.get("checkin_business", 0)),
            )
        )

    return AppConfig(
        poll_interval_seconds=int(raw.get("poll_interval_seconds", 300)),
        request_timeout_seconds=int(raw.get("request_timeout_seconds", 20)),
        retry_count=int(raw.get("retry_count", 3)),
        users=users,
        operators_url=raw.get("traewelling", {}).get("operators_url", "https://traewelling.de/api/v1/operators"),
        operators_path=operators_path,
        operators_cache_ttl_seconds=int(
            raw.get("traewelling", {}).get("operators_cache_ttl_seconds", 86400)
        ),
        station_cache_ttl_seconds=int(
            raw.get("traewelling", {}).get("station_cache_ttl_seconds", DEFAULT_STATION_CACHE_TTL_SECONDS)
        ),
    )


def build_stopovers(
    journey: Dict[str, Any],
    store: StateStore,
    traewelling_client: TraewellingClient,
    user: UserConfig,
    route_times: Optional[List[Dict[str, Optional[int]]]] = None,
) -> List[Dict[str, Any]]:
    route = journey.get("route") or []
    stopover_payload: List[Dict[str, Any]] = []

    if len(route) <= 2:
        return stopover_payload

    # Trip creation should include the full train run; first/last stop are origin/destination.
    for idx in range(1, len(route) - 1):
        stop = route[idx]
        if not isinstance(stop, list) or len(stop) < 2:
            continue

        stop_eva = stop[1]
        try:
            stop_eva_int = int(stop_eva)
        except (TypeError, ValueError):
            stop_eva_int = None

        stop_name = str(stop[0]) if stop and stop[0] is not None else None
        stop_lat, stop_lon = get_stop_coordinates(stop)
        station_id = resolve_station_id(
            store,
            traewelling_client,
            user,
            stop_eva_int,
            stop_name,
            stop_lat,
            stop_lon,
        )
        if not station_id:
            continue

        meta = get_stop_meta(stop)
        timing = route_times[idx] if route_times and idx < len(route_times) else {}
        stopover_payload.append(
            {
                "stationId": station_id,
                "arrival": convert_time_from_epoch(timing.get("arrival_planned") or meta.get("sched_arr") or meta.get("sched_arr_ts")),
                "arrivalReal": convert_time_from_epoch(timing.get("arrival_real") or meta.get("rt_arr") or meta.get("rt_arr_ts")),
                "departure": convert_time_from_epoch(timing.get("departure_planned") or meta.get("sched_dep") or meta.get("sched_dep_ts")),
                "departureReal": convert_time_from_epoch(timing.get("departure_real") or meta.get("rt_dep") or meta.get("rt_dep_ts")),
            }
        )

    return stopover_payload


def should_import(history_item: Dict[str, Any], user: UserConfig) -> bool:
    if user.start_date_epoch is None:
        return True

    checkin_ts = history_item.get("checkin_ts")
    if checkin_ts is None:
        return True

    try:
        item_epoch = int(float(checkin_ts))
    except (TypeError, ValueError):
        return True

    return item_epoch >= user.start_date_epoch


def extract_operator_name(journey: Dict[str, Any], history_item: Dict[str, Any]) -> Tuple[Optional[str], str]:
    def first_operator_from_user_data(source: Any) -> Optional[str]:
        if not isinstance(source, dict):
            return None
        user_data = source.get("user_data")
        if not isinstance(user_data, dict):
            return None
        operators = user_data.get("operators")
        if not isinstance(operators, list):
            return None

        for op in operators:
            if isinstance(op, str) and op.strip():
                return op.strip()
        return None

    journey_op = first_operator_from_user_data(journey)
    if journey_op:
        return journey_op, "journey.user_data.operators"

    history_op = first_operator_from_user_data(history_item)
    if history_op:
        return history_op, "history.user_data.operators"

    backend_name = str(journey.get("backend_name") or "").strip()
    if backend_name:
        return backend_name, "journey.backend_name"

    history_backend_name = str(history_item.get("backend_name") or "").strip()
    if history_backend_name:
        return history_backend_name, "history.backend_name"

    return None, "none"


def sync_one_user(
    user: UserConfig,
    store: StateStore,
    travelynx_client: TravelynxClient,
    traewelling_client: TraewellingClient,
) -> None:
    logging.info("Sync start user=%s", user.name)
    history = travelynx_client.get_history(user)

    imported = 0
    skipped = 0
    failed = 0

    # Travelynx history is usually latest first; oldest-first processing keeps chronology sane.
    for item in sorted(history, key=lambda x: int(float(x.get("checkin_ts", 0)))):
        journey_id = item.get("id")
        if not isinstance(journey_id, int):
            continue

        if not should_import(item, user):
            skipped += 1
            continue

        if store.is_transferred(user.name, journey_id):
            skipped += 1
            continue

        if store.is_retry_blocked(user.name, journey_id):
            skipped += 1
            continue

        journey: Dict[str, Any] = {}
        operator_name: Optional[str] = None
        operator_id: Optional[Any] = None
        operator_source: Optional[str] = None
        trip_payload: Optional[Dict[str, Any]] = None
        checkin_payload: Optional[Dict[str, Any]] = None
        trip_id: Optional[int] = None
        stage = "Fahrt laden"
        try:
            journey = travelynx_client.get_journey(user, journey_id)
            operator_name, operator_source = extract_operator_name(journey, item)

            stage = "Fahrtdaten prüfen"
            final_arrival_epoch = get_journey_final_arrival_epoch(journey)
            now_epoch = int(time.time())
            if final_arrival_epoch is None:
                skipped += 1
                logging.info(
                    "Skipped user=%s journey_id=%s reason=missing_final_arrival_timestamp",
                    user.name,
                    journey_id,
                )
                continue
            if final_arrival_epoch > now_epoch:
                skipped += 1
                logging.info(
                    "Skipped user=%s journey_id=%s reason=trip_not_finished final_arrival_epoch=%s now_epoch=%s",
                    user.name,
                    journey_id,
                    final_arrival_epoch,
                    now_epoch,
                )
                continue

            stations_refreshing = store.refresh_journey_stations(user.name, journey_id, journey)
            from_eva = journey.get("from_eva")
            to_eva = journey.get("to_eva")
            if from_eva is None or to_eva is None:
                raise ValueError("Journey has no from_eva/to_eva")

            from_lat, from_lon = get_latlon(journey, "from_latlon")
            to_lat, to_lon = get_latlon(journey, "to_latlon")

            stage = "Bahnhöfe zuordnen"
            station_origin_id = resolve_station_id(
                store,
                traewelling_client,
                user,
                int(from_eva),
                str(journey.get("from_name") or ""),
                from_lat,
                from_lon,
            )
            station_destination_id = resolve_station_id(
                store,
                traewelling_client,
                user,
                int(to_eva),
                str(journey.get("to_name") or ""),
                to_lat,
                to_lon,
            )
            if not station_origin_id or not station_destination_id:
                raise ValueError("Could not resolve origin or destination station ID")

            stage = "Fahrtdaten prüfen"
            route = journey.get("route") or []
            if len(route) < 2:
                raise ValueError("Journey route is too short")

            route_times = build_route_times(route, journey)
            if route_times is None:
                skipped += 1
                logging.info(
                    "Skipped user=%s journey_id=%s reason=missing_route_times",
                    user.name,
                    journey_id,
                )
                continue

            first_stop = route[0]
            last_stop = route[-1]
            if not isinstance(first_stop, list) or len(first_stop) < 2:
                raise ValueError("Invalid first route stop")
            if not isinstance(last_stop, list) or len(last_stop) < 2:
                raise ValueError("Invalid last route stop")

            try:
                full_origin_eva = int(first_stop[1])
                full_destination_eva = int(last_stop[1])
            except (TypeError, ValueError) as exc:
                raise ValueError("Could not parse full-route EVA identifiers") from exc

            trip_origin_name = str(first_stop[0]) if first_stop[0] is not None else ""
            trip_destination_name = str(last_stop[0]) if last_stop[0] is not None else ""
            trip_origin_lat, trip_origin_lon = get_stop_coordinates(first_stop)
            trip_destination_lat, trip_destination_lon = get_stop_coordinates(last_stop)
            stage = "Bahnhöfe zuordnen"
            trip_origin_id = resolve_station_id(
                store,
                traewelling_client,
                user,
                full_origin_eva,
                trip_origin_name,
                trip_origin_lat,
                trip_origin_lon,
            )
            trip_destination_id = resolve_station_id(
                store,
                traewelling_client,
                user,
                full_destination_eva,
                trip_destination_name,
                trip_destination_lat,
                trip_destination_lon,
            )
            if not trip_origin_id or not trip_destination_id:
                raise ValueError("Could not resolve full-route origin or destination station ID")

            stage = "Betreiber zuordnen"
            logging.info("Operator source for user=%s journey_id=%s source=%s name=%s", user.name, journey_id, operator_source, operator_name)

            operator_id = traewelling_client.resolve_operator(user, operator_name, user.default_operator_id)
            if operator_id is None:
                raise ValueError("Could not resolve operatorId and no default_operator_id configured")

            stage = "Fahrt vorbereiten"
            category = determine_category(str(journey.get("type") or ""))
            stopovers = build_stopovers(journey, store, traewelling_client, user, route_times)

            first_meta = get_stop_meta(first_stop)
            last_meta = get_stop_meta(last_stop)
            trip_origin_departure_planned = convert_time_from_epoch(first_meta.get("sched_dep") or first_meta.get("sched_dep_ts"))
            trip_origin_departure_real = convert_time_from_epoch(first_meta.get("rt_dep") or first_meta.get("rt_dep_ts"))
            trip_destination_arrival_planned = convert_time_from_epoch(last_meta.get("sched_arr") or last_meta.get("sched_arr_ts"))
            trip_destination_arrival_real = convert_time_from_epoch(last_meta.get("rt_arr") or last_meta.get("rt_arr_ts"))

            first_timing = route_times[0]
            last_timing = route_times[-1]
            if not trip_origin_departure_planned:
                trip_origin_departure_planned = convert_time_from_epoch(first_timing.get("departure_planned"))
            if not trip_origin_departure_real:
                trip_origin_departure_real = convert_time_from_epoch(first_timing.get("departure_real"))
            if not trip_destination_arrival_planned:
                trip_destination_arrival_planned = convert_time_from_epoch(last_timing.get("arrival_planned"))
            if not trip_destination_arrival_real:
                trip_destination_arrival_real = convert_time_from_epoch(last_timing.get("arrival_real"))

            if not trip_origin_departure_planned:
                trip_origin_departure_planned = convert_time_from_epoch(journey.get("sched_dep_ts"))
            if not trip_origin_departure_real:
                trip_origin_departure_real = convert_time_from_epoch(journey.get("rt_dep_ts"))
            if not trip_destination_arrival_planned:
                trip_destination_arrival_planned = convert_time_from_epoch(journey.get("sched_arr_ts"))
            if not trip_destination_arrival_real:
                trip_destination_arrival_real = convert_time_from_epoch(journey.get("rt_arr_ts"))

            trip_payload = build_trip_payload(
                journey=journey,
                station_origin_id=trip_origin_id,
                station_destination_id=trip_destination_id,
                origin_departure_planned=trip_origin_departure_planned,
                origin_departure_real=trip_origin_departure_real,
                destination_arrival_planned=trip_destination_arrival_planned,
                destination_arrival_real=trip_destination_arrival_real,
                operator_id=operator_id,
                category=category,
                stopovers=stopovers,
            )

            if stations_refreshing:
                store.complete_station_refresh(user.name, journey_id)
            stage = "Fahrt erstellen"
            trip_id = traewelling_client.create_trip(user, trip_payload)

            line_name = str(trip_payload["lineName"])
            checkin_payload = build_checkin_payload(
                user=user,
                journey_id=journey_id,
                line_name=line_name,
                start_station_id=station_origin_id,
                destination_station_id=station_destination_id,
                departure=convert_time_from_epoch(journey.get("sched_dep_ts")),
                arrival=convert_time_from_epoch(journey.get("sched_arr_ts")),
                trip_id=trip_id,
            )

            stage = "Check-in erstellen"
            checkin_id = traewelling_client.create_checkin(user, checkin_payload)
            stage = "Übertragung speichern"
            store.mark_transferred(user.name, journey_id, trip_id, checkin_id)
            imported += 1
            logging.info("Imported user=%s journey_id=%s trip_id=%s checkin_id=%s", user.name, journey_id, trip_id, checkin_id)
        except Exception as exc:  # noqa: BLE001
            failed += 1
            logging.exception("Failed import user=%s journey_id=%s error=%s", user.name, journey_id, exc)
            diagnostics = {
                "travelynx_history": item,
                "travelynx_journey": journey if journey else None,
                "operator_source": operator_source,
                "trip_payload": trip_payload,
                "checkin_payload": checkin_payload,
                "created_trip_id": trip_id,
                "traewelling_response": {
                    "status": exc.status_code,
                    "body": exc.response_body,
                } if isinstance(exc, TraewellingRequestError) else None,
            }
            retry_not_before = exc.retry_not_before if isinstance(exc, TraewellingRequestError) else None
            store.record_failure(
                user, journey_id, stage, exc, journey, operator_name, operator_id, diagnostics, retry_not_before,
            )

    logging.info("Sync done user=%s imported=%s skipped=%s failed=%s", user.name, imported, skipped, failed)


def run_loop(config: AppConfig, store: StateStore) -> None:
    travelynx_client = TravelynxClient(timeout_seconds=config.request_timeout_seconds)
    traewelling_client = TraewellingClient(
        timeout_seconds=config.request_timeout_seconds,
        retry_count=config.retry_count,
        operators_url=config.operators_url,
        operators_path=config.operators_path,
        operators_cache_ttl_seconds=config.operators_cache_ttl_seconds,
    )

    while True:
        cycle_started = time.time()
        for user in config.users:
            if not user.active:
                logging.info("Skipping inactive user=%s", user.name)
                continue
            try:
                sync_one_user(user, store, travelynx_client, traewelling_client)
            except Exception as exc:  # noqa: BLE001
                logging.exception("Unexpected user sync failure user=%s error=%s", user.name, exc)

        elapsed = time.time() - cycle_started
        sleep_seconds = max(0, config.poll_interval_seconds - int(elapsed))
        logging.info("Cycle complete. sleeping=%ss", sleep_seconds)
        time.sleep(sleep_seconds)


def main() -> None:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(message)s",
    )

    config_path = os.getenv("CONFIG_PATH", DEFAULT_CONFIG_PATH)
    state_db_path = os.getenv("STATE_DB_PATH", DEFAULT_STATE_DB_PATH)

    if not os.path.exists(config_path):
        raise FileNotFoundError(
            f"Config file not found: {config_path}. Copy config/config.example.json to config/config.json"
        )

    config = load_config(config_path)
    if not config.users:
        raise ValueError("No users configured")

    store = StateStore(state_db_path, station_cache_ttl_seconds=config.station_cache_ttl_seconds)
    start_dashboard(state_db_path)
    run_loop(config, store)


if __name__ == "__main__":
    main()
