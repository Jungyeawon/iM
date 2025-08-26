# utils.py — Spotify API 공용 유틸 (search pagination 지원)
from __future__ import annotations
import os, time
from typing import Dict, List, Optional
import pandas as pd
from dotenv import load_dotenv
import spotipy
from spotipy.oauth2 import SpotifyClientCredentials

# ─────────────────────────────────────────────────────
# 0) 초기화: .env 로드 + Spotipy 클라이언트(싱글톤)
# ─────────────────────────────────────────────────────
_SP_CLIENT: Optional[spotipy.Spotify] = None

def _get_sp() -> spotipy.Spotify:
    global _SP_CLIENT
    if _SP_CLIENT is None:
        load_dotenv()
        cid = os.getenv("SPOTIPY_CLIENT_ID")
        csc = os.getenv("SPOTIPY_CLIENT_SECRET")
        if not cid or not csc:
            raise RuntimeError("환경변수 누락: SPOTIPY_CLIENT_ID / SPOTIPY_CLIENT_SECRET")
        _SP_CLIENT = spotipy.Spotify(
            auth_manager=SpotifyClientCredentials(client_id=cid, client_secret=csc),
            requests_timeout=10
        )
    return _SP_CLIENT

# ─────────────────────────────────────────────────────
# 1) 기본 API 래퍼
# ─────────────────────────────────────────────────────
def search_artist(name: str) -> Optional[dict]:
    sp = _get_sp()
    res = sp.search(q=name, type="artist", limit=1)
    items = res.get("artists", {}).get("items", [])
    return items[0] if items else None

def artist_top_track_ids(artist_id: str, limit: int = 10) -> List[str]:
    """artist_top_tracks 는 구조적으로 최대 10개만 반환."""
    sp = _get_sp()
    tracks = sp.artist_top_tracks(artist_id).get("tracks", [])[:limit]
    return [t["id"] for t in tracks if t.get("id")]

def fetch_tracks_meta(track_ids: List[str]) -> List[dict]:
    """트랙 메타데이터 일괄 조회(tracks API, 50개 단위)."""
    if not track_ids:
        return []
    sp = _get_sp()
    out: List[dict] = []
    for i in range(0, len(track_ids), 50):
        batch = track_ids[i:i+50]
        out.extend(sp.tracks(batch)["tracks"])
    return out

# (옵션) 오디오 특성 — 현재 프로젝트에선 사용 안 하지만 유지
FEATURE_COLS = [
    "danceability","energy","valence","tempo",
    "acousticness","instrumentalness","liveness","speechiness",
    "key","mode","time_signature"
]

def fetch_audio_features_safe(track_ids: List[str], mode: str = "batch_then_fallback") -> Dict[str, dict]:
    sp = _get_sp()
    feats: Dict[str, dict] = {}

    def _single(tid: str) -> Optional[dict]:
        try:
            return sp.audio_features([tid])[0]
        except Exception:
            return None

    if mode == "single":
        for tid in track_ids:
            f = _single(tid)
            if f: feats[tid] = f
            time.sleep(0.2)
        return feats

    try:
        for i in range(0, len(track_ids), 100):
            batch = track_ids[i:i+100]
            res = sp.audio_features(batch)
            for f in (res or []):
                if f and f.get("id"): feats[f["id"]] = f
    except Exception:
        feats = {}
        for tid in track_ids:
            f = _single(tid)
            if f: feats[tid] = f
            time.sleep(0.2)
    return feats

# ─────────────────────────────────────────────────────
# 2) DataFrame 빌더
# ─────────────────────────────────────────────────────
BASIC_COLS = [
    "artist","track_name","popularity","duration_ms","explicit","preview_url",
    "album_name","album_id","album_release_date","album_release_date_precision",
    "album_total_tracks","album_type","available_markets_len"
]

def build_meta_df(meta_items: List[dict]) -> pd.DataFrame:
    rows = []
    for t in meta_items:
        if not t: 
            continue
        album = t.get("album", {}) or {}
        rows.append({
            "track_id": t.get("id"),
            "artist": ", ".join(a["name"] for a in (t.get("artists") or [])),
            "track_name": t.get("name"),
            "popularity": t.get("popularity"),
            "duration_ms": t.get("duration_ms"),
            "explicit": t.get("explicit"),
            "preview_url": t.get("preview_url"),
            "album_name": album.get("name"),
            "album_id": album.get("id"),
            "album_release_date": album.get("release_date"),
            "album_release_date_precision": album.get("release_date_precision"),
            "album_total_tracks": album.get("total_tracks"),
            "album_type": album.get("album_type"),
            "available_markets_len": len(t.get("available_markets") or []),
        })
    df = pd.DataFrame(rows).drop_duplicates(subset=["track_id"])
    df["release_year"] = pd.to_datetime(df["album_release_date"], errors="coerce").dt.year
    df["duration_min"] = (df["duration_ms"] / 60000).round(2)
    return df

def merge_features(df_meta: pd.DataFrame, feat_map: Dict[str, dict]) -> pd.DataFrame:
    if df_meta.empty or not feat_map:
        return df_meta
    feat_rows = []
    for tid, f in feat_map.items():
        row = {"track_id": tid}
        for c in FEATURE_COLS + ["duration_ms"]:
            row[c] = f.get(c)
        feat_rows.append(row)
    fdf = pd.DataFrame(feat_rows)
    return df_meta.merge(fdf, on="track_id", how="left")

# ─────────────────────────────────────────────────────
# 3) 검색 기반(페이지네이션) 수집
# ─────────────────────────────────────────────────────
def search_tracks_by_artist_paged(
    artist_name: str,
    market: Optional[str] = None,
    limit: int = 100
) -> pd.DataFrame:
    """
    검색 API로 아티스트 트랙을 페이지네이션하며 수집.
    - Spotify search: limit<=50, offset로 페이지 이동
    - 반환: 메타 DF (track_id 중복 제거)
    """
    sp = _get_sp()
    items_all: List[dict] = []
    offset = 0
    page_size = 50  # Spotify search API max

    # 한 번 호출해서 total 파악
    first = sp.search(
        q=f'artist:"{artist_name}"',
        type="track",
        market=market,
        limit=min(page_size, limit),
        offset=offset
    )
    total = first.get("tracks", {}).get("total", 0) or 0
    items_all.extend(first.get("tracks", {}).get("items", []) or [])

    # 목표 개수 = min(요청 limit, total)
    target = min(limit, total)

    # 이미 충분하면 종료
    if len(items_all) < target:
        offset += len(first.get("tracks", {}).get("items", []) or [])

        # total을 기준으로 끝까지 순회
        while offset < total and len(items_all) < target:
            batch = sp.search(
                q=f'artist:"{artist_name}"',
                type="track",
                market=market,
                limit=min(page_size, target - len(items_all)),
                offset=offset
            )
            batch_items = batch.get("tracks", {}).get("items", []) or []
            if not batch_items:
                # 방어: 빈 페이지가 나와도 다음 offset으로 진행
                offset += page_size
                continue

            items_all.extend(batch_items)
            offset += len(batch_items)

            # 추가 방어: 혹시 API가 같은 오프셋에서 같은 결과를 주는 등 비정상일 때 탈출
            if len(batch_items) < 1:
                break

    # 중복 제거
    meta_df = build_meta_df(items_all).drop_duplicates(subset=["track_id"])

    # 혹시 중복 제거 후 target보다 적게 남으면, 다음 오프셋을 더 시도(추가 확보 시도)
    # (과도한 루프 방지를 위해 최대 3페이지까지만 추가 시도)
    tries = 0
    while len(meta_df) < target and offset < total and tries < 3:
        batch = sp.search(
            q=f'artist:"{artist_name}"',
            type="track",
            market=market,
            limit=min(page_size, target - len(meta_df)),
            offset=offset
        )
        batch_items = batch.get("tracks", {}).get("items", []) or []
        if not batch_items:
            offset += page_size
            tries += 1
            continue

        # 누적 후 다시 중복 제거
        extra_df = build_meta_df(batch_items)
        meta_df = pd.concat([meta_df, extra_df], ignore_index=True).drop_duplicates(subset=["track_id"])
        offset += len(batch_items)
        tries += 1

    # 최종적으로 target보다 적을 수 있음(실제 고유 트랙 수 부족/market 제한/동일곡 중복 등)
    # 이 경우 meta_df 그대로 반환
    # (원하면 여기서 부족 사유를 로그/경고로 표시할 수 있음)
    return meta_df

# (이전 단일 배치 검색 함수도 유지)
def search_tracks_by_artist(artist_name: str, market: Optional[str] = None, limit: int = 20) -> pd.DataFrame:
    sp = _get_sp()
    res = sp.search(q=f'artist:"{artist_name}"', type="track", market=market, limit=limit)
    items = res.get("tracks", {}).get("items", []) or []
    return build_meta_df(items)

# ─────────────────────────────────────────────────────
# 4) 고수준 편의 함수
# ─────────────────────────────────────────────────────
def fetch_artist_top_df(
    artist_name: str,
    limit: int = 10,
    include_features: bool = False,
    feature_mode: str = "batch_then_fallback",
    use_search: bool = False,           # ← 추가: 검색 기반으로 limit까지
    market: Optional[str] = None        # ← 추가: KR 등 지역 필터
) -> pd.DataFrame:
    """
    아티스트 이름 -> 트랙 메타 DF
    - 기본: top tracks (Spotify가 최대 10곡 제공)
    - use_search=True: search + pagination 으로 limit까지 수집
    """
    if use_search:
        df = search_tracks_by_artist_paged(artist_name, market=market, limit=limit)
    else:
        artist = search_artist(artist_name)
        if not artist:
            return pd.DataFrame()
        ids = artist_top_track_ids(artist["id"], limit=limit)  # 실질적 최대 10
        meta_items = fetch_tracks_meta(ids)
        df = build_meta_df(meta_items)

    if include_features and not df.empty:
        feat_map = fetch_audio_features_safe(df["track_id"].tolist(), mode=feature_mode)
        df = merge_features(df, feat_map)

    ordered = ["track_id"] + BASIC_COLS + ["release_year","duration_min"] + FEATURE_COLS
    cols = [c for c in ordered if c in df.columns] + [c for c in df.columns if c not in ordered]
    return df[cols]