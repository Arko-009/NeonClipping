import os
import re
import json
import hashlib
import socket
import time
import threading
import datetime
from pathlib import Path
import httplib2
import requests as _requests
import google_auth_httplib2
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from googleapiclient.errors import HttpError
from fastapi import HTTPException
from pydantic import BaseModel

_ACRONYMS = {"GTA", "GTAV", "GTA5", "GTA6", "PS5", "PS4", "PC", "HD", "4K", "60FPS", "FPS", "OP", "NPC", "RP", "IRL", "DLC", "VS", "UI", "AI", "VIP", "RP", "TV"}
_TITLE_STOPWORDS = {"the", "a", "an", "in", "on", "at", "to", "of", "for", "with", "this", "that", "from", "into", "about", "when", "his", "her", "he", "she", "they", "him", "bro", "gta", "shorts", "short", "clip", "clips", "moment", "moments", "run", "wild", "chaos", "insane", "close", "call", "epic", "action", "scenes", "video"}
_DEFAULT_YT_POLICY = {
    "paused_until": 0,
    "pause_reason": "",
    "daily_cap": 2,
    "min_gap_hours": 6.0,
    "min_clip_size_mb": 4.5,
    "jitter_minutes": True,
}


def get_youtube_policy(root_dir: Path) -> dict:
    policy_file = root_dir / "data" / "youtube_policy.json"
    policy = dict(_DEFAULT_YT_POLICY)
    if policy_file.exists():
        try:
            loaded = json.loads(policy_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                policy.update(loaded)
        except Exception:
            pass
    return policy


def save_youtube_policy(root_dir: Path, policy: dict) -> dict:
    data_dir = root_dir / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    merged = {**_DEFAULT_YT_POLICY, **policy}
    (data_dir / "youtube_policy.json").write_text(json.dumps(merged, indent=2), encoding="utf-8")
    return merged


def get_cooldown_status(root_dir: Path, now_ts: float = None) -> dict:
    policy = get_youtube_policy(root_dir)
    now_ts = time.time() if now_ts is None else float(now_ts)
    paused_until = float(policy.get("paused_until") or 0)
    active = paused_until > now_ts
    until_str = ""
    if active:
        until_dt = datetime.datetime.fromtimestamp(paused_until).astimezone()
        until_str = until_dt.strftime("%b %d, %I:%M %p")
    return {
        "active": active,
        "paused_until": paused_until if active else 0,
        "until_str": until_str,
        "remaining_seconds": max(0, int(paused_until - now_ts)),
        "reason": str(policy.get("pause_reason") or "") if active else "",
        "policy": policy,
    }


def sanitize_youtube_title(raw_title: str) -> str:
    """Clean repetitive batch numbering (#39, 16x), double #shorts, and shouting caps."""
    text = str(raw_title or "").strip()
    if " - " in text:
        head, tail = text.rsplit(" - ", 1)
        if re.fullmatch(r"[0-9a-fA-F]{6}", tail.strip()):
            text = head.strip()
    text = re.sub(r"#shorts\b", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*#\d+[a-zA-Z]?\b", "", text)
    text = re.sub(r"\b\d+[xX]\b", "", text)
    text = re.sub(r"\s{2,}", " ", text).strip(" |·-")

    alpha = [c for c in text if c.isalpha()]
    if alpha and sum(1 for c in alpha if c.isupper()) / len(alpha) >= 0.7:
        words = []
        for idx, tok in enumerate(text.split()):
            bare = re.sub(r"[^A-Za-z0-9]", "", tok).upper()
            if bare in _ACRONYMS:
                words.append(tok.upper())
            elif idx == 0:
                words.append(tok.capitalize())
            else:
                words.append(tok.lower())
        text = " ".join(words)

    if not text or len(text) < 3:
        text = "Unbelievable gaming highlight"
    if len(text) > 90:
        text = text[:90].rsplit(" ", 1)[0].rstrip(" ,.;:-")
    return f"{text} #shorts"[:100]


def normalize_title_key(title: str) -> tuple:
    cleaned = re.sub(r"#shorts\b", "", str(title or ""), flags=re.IGNORECASE)
    cleaned = re.sub(r"#\d+[a-zA-Z]?\b", "", cleaned)
    cleaned = re.sub(r"[^a-zA-Z0-9\s]", " ", cleaned).lower()
    tokens = [w for w in cleaned.split() if not w.isdigit()]
    core = {w for w in tokens if w not in _TITLE_STOPWORDS and len(w) > 1}
    return " ".join(tokens), core


def is_duplicate_youtube_title(title: str, existing_titles: list) -> bool:
    canon, core = normalize_title_key(title)
    if not canon:
        return False
    toks = set(canon.split())
    for prev in existing_titles:
        p_canon, p_core = normalize_title_key(prev)
        if not p_canon:
            continue
        if canon == p_canon:
            return True
        if core and p_core:
            inter = len(core & p_core)
            union = len(core | p_core)
            if union and (inter / union) >= 0.72:
                return True
        p_toks = set(p_canon.split())
        if toks and p_toks and (len(toks & p_toks) / len(toks | p_toks)) >= 0.80:
            return True
    return False


def _clip_data_meta(data_dir: Path, filename: str) -> dict:
    stem = Path(filename).stem
    if " - " not in stem:
        return {}
    short_id = stem.rsplit(" - ", 1)[1].strip()
    for candidate in data_dir.glob(f"{short_id}*.json"):
        if candidate.name.endswith((".state.json", ".request.json", ".words.json")):
            continue
        try:
            parsed = json.loads(candidate.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    return {}


def _extract_transcript_text(filename: str, saved_dir: Path, data_dir: Path) -> str:
    try:
        from instagram_publisher import extract_clip_transcript
        txt = extract_clip_transcript(filename, saved_dir, data_dir)
        if txt:
            return txt
    except Exception:
        pass
    meta = _clip_data_meta(data_dir, filename)
    words = (meta.get("settings") or {}).get("words") or []
    return " ".join(str(w.get("text", "")).strip() for w in words if w.get("text")).strip()


def build_youtube_metadata(root_dir: Path, saved_dir: Path, filename: str, raw_title: str = None) -> dict:
    """Build clean human title, unique transcript-grounded description, and topic tags (no bot footer)."""
    title = sanitize_youtube_title(raw_title or Path(filename).stem)
    base_title = re.sub(r"\s*#shorts\b", "", title, flags=re.IGNORECASE).strip()
    data_dir = root_dir / "data"
    transcript = _extract_transcript_text(filename, saved_dir, data_dir)

    lower_all = f"{base_title} {transcript}".lower()
    hashtags = ["#shorts"]
    tags = ["shorts"]
    if "gta 6" in lower_all or "gta6" in lower_all or "leonida" in lower_all or "lucia" in lower_all:
        hashtags.append("#gta6")
        tags.extend(["gta6", "grandtheftauto6"])
    elif "gta 5" in lower_all or "gta5" in lower_all or "mega ramp" in lower_all:
        hashtags.append("#gta5")
        tags.extend(["gta5", "gtav"])
    if any(k in lower_all for k in ("carry", "carryislive", "carryminati")):
        tags.append("carryislive")
    if any(k in lower_all for k in ("roast", "insult", "funny", "lol", "bro", "sold", "refund")):
        hashtags.append("#gamingcomedy")
        tags.extend(["funny", "comedy"])
    else:
        hashtags.append("#gaming")
        tags.append("gaming")

    _, core_tokens = normalize_title_key(base_title)
    for w in sorted(core_tokens):
        if w not in tags and len(tags) < 7:
            tags.append(w)

    snippet = ""
    if transcript:
        words = transcript.split()
        snippet = " ".join(words[:24]).strip()
        if len(words) > 24:
            snippet += "..."

    idx = int(hashlib.md5(filename.encode("utf-8")).hexdigest()[:6], 16) % 4
    if snippet:
        openers = [
            f"{base_title}\n\n\"{snippet}\"",
            f"{base_title} — {snippet}",
            f"{snippet}\n\n({base_title})",
            f"{base_title}\n\nClip moment: {snippet}",
        ]
        body_desc = openers[idx]
    else:
        fallbacks = [
            f"{base_title}",
            f"{base_title} — wild in-game moment.",
            f"Caught this live: {base_title}.",
            f"How did that happen? {base_title}.",
        ]
        body_desc = fallbacks[idx]

    description = f"{body_desc}\n\n{' '.join(hashtags[:3])}"[:5000]
    return {"title": title, "description": description, "tags": tags}


def _score_clip_for_youtube(path: Path, data_dir: Path, raw_title: str) -> float:
    """Prefer facecam + spoken-dialogue clips over silent gameplay or tiny static scenes."""
    size_mb = path.stat().st_size / (1024 * 1024)
    meta = _clip_data_meta(data_dir, path.name)
    settings = meta.get("settings") or {}
    result = meta.get("result") or {}
    layout = str(settings.get("layout") or "").lower()
    cap_words = int(result.get("caption_words") or len(settings.get("words") or []))
    features = settings.get("features") or {}
    llm = float(features.get("llm") or 0.5)

    score = 0.0
    if layout in ("stack", "bottom", "side", "circle") or layout.startswith("pip_"):
        score += 40.0
    if cap_words >= 8:
        score += 30.0
    elif cap_words > 0:
        score += 12.0
    elif _extract_transcript_text(path.name, path.parent, data_dir):
        score += 20.0
    score += 20.0 * max(0.0, min(1.0, llm))
    # Slight boost for comedy/dialogue titles over generic ramp runs
    if re.search(r"#\d+", raw_title):
        score -= 10.0
    if 8.0 <= size_mb <= 55.0:
        score += 5.0
    return score


def _slot_jitter_minutes(seed_key: str) -> int:
    return 7 + (int(hashlib.md5(seed_key.encode("utf-8")).hexdigest()[:6], 16) % 17)

_LOCAL_PROXY_HOST = '127.0.0.1'
_LOCAL_PROXY_PORT = 18888

def _is_local_proxy_active() -> bool:
    try:
        with socket.create_connection((_LOCAL_PROXY_HOST, _LOCAL_PROXY_PORT), timeout=0.2):
            return True
    except Exception:
        return False

def _make_auth_request() -> Request:
    if _is_local_proxy_active():
        sess = _requests.Session()
        proxy_url = f'http://{_LOCAL_PROXY_HOST}:{_LOCAL_PROXY_PORT}'
        sess.proxies = {'http': proxy_url, 'https': proxy_url}
        return Request(session=sess)
    return Request()

def _build_youtube_service(creds):
    """Builds YouTube v3 client with scoped proxy only when active, avoiding global os.environ pollution."""
    if _is_local_proxy_active():
        proxy_info = httplib2.ProxyInfo(httplib2.socks.PROXY_TYPE_HTTP, _LOCAL_PROXY_HOST, _LOCAL_PROXY_PORT)
        http = httplib2.Http(proxy_info=proxy_info)
        authed_http = google_auth_httplib2.AuthorizedHttp(creds, http=http)
        return build('youtube', 'v3', http=authed_http)
    return build('youtube', 'v3', credentials=creds)

SCOPES = [
    'https://www.googleapis.com/auth/youtube.upload',
    'https://www.googleapis.com/auth/youtube.readonly'
]

upload_tasks = {}
active_flows = {}
batch_tasks = {}

def get_credentials(root_dir: Path):
    secrets_file = root_dir / 'client_secrets.json'
    token_file = root_dir / 'token.json'

    if not secrets_file.exists():
        return None, "client_secrets.json not found in project root"

    creds = None
    if token_file.exists():
        try:
            creds = Credentials.from_authorized_user_file(str(token_file), SCOPES)
        except Exception:
            creds = None

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(_make_auth_request())
                with open(token_file, 'w', encoding='utf-8') as f:
                    f.write(creds.to_json())
            except Exception:
                creds = None
    return creds, None

def get_channel_info(creds):
    try:
        service = _build_youtube_service(creds)
        res = service.channels().list(part='snippet,statistics', mine=True).execute()
        items = res.get('items', [])
        if not items:
            return {
                'channel_id': 'default',
                'title': 'YouTube Channel (Active)',
                'description': '',
                'custom_url': '',
                'thumbnail': '',
                'subscribers': '0',
                'video_count': '0'
            }
        item = items[0]
        snippet = item.get('snippet', {})
        stats = item.get('statistics', {})
        return {
            'channel_id': item.get('id'),
            'title': snippet.get('title') or 'YouTube Channel',
            'description': snippet.get('description'),
            'custom_url': snippet.get('customUrl'),
            'thumbnail': snippet.get('thumbnails', {}).get('default', {}).get('url'),
            'subscribers': stats.get('subscriberCount', '0'),
            'video_count': stats.get('videoCount', '0')
        }
    except Exception as e:
        return {'channel_id': 'default', 'title': 'Connected Channel', 'error': str(e)}

def execute_upload(task_id: str, root_dir: Path, video_path: Path, title: str, description: str, tags: list, privacy: str, publish_at: str = None):
    task = upload_tasks[task_id]
    task['status'] = 'uploading'
    task['progress'] = 0

    try:
        creds, err = get_credentials(root_dir)
        if not creds or not creds.valid:
            task['status'] = 'error'
            task['error'] = 'Not authenticated. Please connect your YouTube account first.'
            return

        service = _build_youtube_service(creds)

        status_body = {
            'selfDeclaredMadeForKids': False
        }
        if publish_at:
            status_body['privacyStatus'] = 'private'
            status_body['publishAt'] = publish_at
        else:
            status_body['privacyStatus'] = privacy

        body = {
            'snippet': {
                'title': title[:100],
                'description': description[:5000],
                'tags': tags,
                'categoryId': '20'  # Gaming
            },
            'status': status_body
        }

        media = MediaFileUpload(
            str(video_path),
            chunksize=1024 * 1024 * 2,
            resumable=True,
            mimetype='video/mp4'
        )

        req = service.videos().insert(
            part='snippet,status',
            body=body,
            media_body=media
        )

        response = None
        while response is None:
            upload_status, response = req.next_chunk()
            if upload_status:
                task['progress'] = int(upload_status.progress() * 100)
                task['message'] = f"Uploading: {task['progress']}%"

        video_id = response.get('id')
        task['status'] = 'done'
        task['progress'] = 100
        task['video_id'] = video_id
        task['shorts_url'] = f"https://youtube.com/shorts/{video_id}"
        task['watch_url'] = f"https://youtu.be/{video_id}"

        if publish_at:
            task['scheduled'] = True
            task['publish_at'] = publish_at
            task['message'] = f"Cloud Scheduled! Will go public automatically at {publish_at}."
            try:
                import publisher_scheduler
                import datetime
                dt = datetime.datetime.fromisoformat(publish_at.replace('Z', '+00:00'))
                local_dt = dt.astimezone()
                local_str = local_dt.strftime('%b %d, %I:%M %p')
                publisher_scheduler.scheduler.log_publish(
                    "youtube", video_path.name, title, task['shorts_url'], status="scheduled",
                    meta={"publish_at": publish_at, "video_id": video_id, "publish_at_local": local_str}
                )
                publisher_scheduler.scheduler.add_scheduled(
                    "youtube", video_path.name, title, dt.timestamp(), local_str,
                    {"video_id": video_id, "shorts_url": task['shorts_url'], "publish_at": publish_at}
                )
                publisher_scheduler.scheduler.prune_dual_scheduled(video_path.parent)
            except Exception:
                pass
        else:
            task['message'] = "Uploaded successfully!"
            try:
                import publisher_scheduler
                publisher_scheduler.scheduler.log_publish(
                    "youtube", video_path.name, title, task['shorts_url'], status="published",
                    meta={"video_id": video_id}
                )
                publisher_scheduler.scheduler.prune_dual_scheduled(video_path.parent)
            except Exception:
                pass
    except HttpError as e:
        task['status'] = 'error'
        try:
            err_details = json.loads(e.content.decode('utf-8'))
            task['error'] = err_details.get('error', {}).get('message', str(e))
        except Exception:
            task['error'] = str(e)
    except Exception as e:
        task['status'] = 'error'
        task['error'] = str(e)

def execute_batch_upload(batch_id: str, root_dir: Path, saved_dir: Path, clip_plans: list):
    task = batch_tasks[batch_id]
    task['status'] = 'uploading'
    total = len(clip_plans)
    task['total'] = total
    task['completed_clips'] = []
    task['failed_clips'] = []

    try:
        creds, err = get_credentials(root_dir)
        if not creds or not creds.valid:
            task['status'] = 'error'
            task['error'] = 'Not authenticated. Please connect your YouTube account first.'
            return

        service = _build_youtube_service(creds)

        for idx, plan in enumerate(clip_plans):
            task['current_index'] = idx + 1
            filename = plan['filename']
            task['current_filename'] = filename
            publish_at = plan['publish_at']
            video_path = saved_dir / filename
            if not video_path.exists():
                task['failed_clips'].append({'filename': filename, 'error': 'File not found on disk'})
                continue

            raw_title = plan.get('title') or video_path.stem
            meta = build_youtube_metadata(root_dir, saved_dir, filename, raw_title)
            title = meta['title']
            description = plan.get('description') or meta['description']
            tags = plan.get('tags') or meta['tags']

            status_body = {
                'privacyStatus': 'private',
                'publishAt': publish_at,
                'selfDeclaredMadeForKids': False
            }
            body = {
                'snippet': {
                    'title': title,
                    'description': description,
                    'tags': tags,
                    'categoryId': '20'
                },
                'status': status_body
            }

            try:
                media = MediaFileUpload(
                    str(video_path),
                    chunksize=1024 * 1024 * 2,
                    resumable=True,
                    mimetype='video/mp4'
                )

                req = service.videos().insert(
                    part='snippet,status',
                    body=body,
                    media_body=media
                )

                response = None
                retries = 0
                while response is None:
                    try:
                        upload_status, response = req.next_chunk()
                        retries = 0
                        if upload_status:
                            pct = int(upload_status.progress() * 100)
                            overall = int(((idx + upload_status.progress()) / total) * 100)
                            task['progress'] = overall
                            task['message'] = f"Uploading Short {idx+1}/{total}: {pct}% ({title[:30]}...)"
                    except (HttpError, Exception) as chunk_err:
                        if isinstance(chunk_err, HttpError) and chunk_err.resp.status in (401, 403):
                            raise
                        retries += 1
                        if retries > 3:
                            raise chunk_err
                        time.sleep(retries * 2)

                video_id = response.get('id')
                shorts_url = f"https://youtube.com/shorts/{video_id}"

                import publisher_scheduler
                import datetime
                dt = datetime.datetime.fromisoformat(publish_at.replace('Z', '+00:00'))
                local_dt = dt.astimezone()
                local_str = local_dt.strftime('%b %d, %I:%M %p')
                publisher_scheduler.scheduler.log_publish(
                    "youtube", filename, title, shorts_url, status="scheduled",
                    meta={"publish_at": publish_at, "video_id": video_id, "publish_at_local": local_str}
                )
                publisher_scheduler.scheduler.add_scheduled(
                    "youtube", filename, title, dt.timestamp(), local_str,
                    {"video_id": video_id, "shorts_url": shorts_url, "publish_at": publish_at}
                )

                task['completed_clips'].append({
                    'filename': filename,
                    'title': title,
                    'shorts_url': shorts_url,
                    'publish_at': publish_at
                })

            except HttpError as clip_http_err:
                err_msg = str(clip_http_err)
                try:
                    err_details = json.loads(clip_http_err.content.decode('utf-8'))
                    err_msg = err_details.get('error', {}).get('message', str(clip_http_err))
                except Exception:
                    pass
                task['failed_clips'].append({'filename': filename, 'error': err_msg})
                # If daily quota exceeded, stop remaining clips
                if 'quotaExceeded' in err_msg or clip_http_err.resp.status == 403:
                    task['message'] = f"YouTube daily quota reached. Scheduled {len(task['completed_clips'])} Shorts."
                    break
            except Exception as clip_err:
                task['failed_clips'].append({'filename': filename, 'error': str(clip_err)})

        if len(task['completed_clips']) > 0:
            task['status'] = 'done'
            task['progress'] = 100
            try:
                import publisher_scheduler
                publisher_scheduler.scheduler.prune_dual_scheduled(saved_dir)
            except Exception:
                pass
            if task['failed_clips']:
                task['message'] = f"Scheduled {len(task['completed_clips'])}/{total} Shorts on YouTube Cloud! ({len(task['failed_clips'])} failed)"
            else:
                task['message'] = f"Successfully scheduled all {len(task['completed_clips'])} Shorts on YouTube Cloud!"
        else:
            task['status'] = 'error'
            task['error'] = task['failed_clips'][0]['error'] if task['failed_clips'] else 'Batch upload failed.'

    except HttpError as e:
        task['status'] = 'error'
        try:
            err_details = json.loads(e.content.decode('utf-8'))
            task['error'] = err_details.get('error', {}).get('message', str(e))
        except Exception:
            task['error'] = str(e)
    except Exception as e:
        task['status'] = 'error'
        task['error'] = str(e)

def attach(app, ROOT_DIR: Path, SAVED_DIR: Path):
    class UploadReq(BaseModel):
        filename: str
        title: str = None
        description: str = None
        tags: list = None
        privacy: str = "public"
        publish_at: str = None
        force: bool = False

    class CooldownReq(BaseModel):
        days: float = None
        reason: str = ""
        daily_cap: int = None
        min_gap_hours: float = None
        clear: bool = False

    @app.get('/youtube/cooldown')
    def yt_get_cooldown():
        return get_cooldown_status(ROOT_DIR)

    @app.post('/youtube/cooldown')
    def yt_set_cooldown(req: CooldownReq):
        policy = get_youtube_policy(ROOT_DIR)
        if req.clear:
            policy['paused_until'] = 0
            policy['pause_reason'] = ''
        else:
            if req.days is not None:
                policy['paused_until'] = time.time() + max(0.0, float(req.days)) * 86400.0
                policy['pause_reason'] = req.reason or f"Recovery cooldown ({req.days:g} days)"
            if req.daily_cap is not None:
                policy['daily_cap'] = max(1, min(6, int(req.daily_cap)))
            if req.min_gap_hours is not None:
                policy['min_gap_hours'] = max(1.0, min(24.0, float(req.min_gap_hours)))
        save_youtube_policy(ROOT_DIR, policy)
        return get_cooldown_status(ROOT_DIR)

    @app.get('/youtube/status')
    def yt_status():
        secrets_file = ROOT_DIR / 'client_secrets.json'
        token_file = ROOT_DIR / 'token.json'
        has_secrets = secrets_file.exists()
        has_token = token_file.exists()

        channel = None
        is_connected = False
        if has_secrets and has_token:
            creds, _ = get_credentials(ROOT_DIR)
            if creds and creds.valid:
                is_connected = True
                channel = get_channel_info(creds)

        return {
            'has_secrets': has_secrets,
            'is_connected': is_connected,
            'channel': channel
        }

    @app.get('/youtube/auth-url')
    def yt_auth_url():
        secrets_file = ROOT_DIR / 'client_secrets.json'
        if not secrets_file.exists():
            raise HTTPException(404, "client_secrets.json not found")
        flow = Flow.from_client_secrets_file(
            str(secrets_file),
            scopes=SCOPES,
            redirect_uri='http://localhost:8770/'
        )
        auth_url, state = flow.authorization_url(prompt='consent', access_type='offline')
        active_flows[state] = flow
        return {'auth_url': auth_url, 'state': state}

    @app.post('/youtube/exchange-token')
    def yt_exchange(req: dict):
        code = req.get('code')
        state = req.get('state')
        if not code:
            raise HTTPException(400, "Missing authorization code")
        secrets_file = ROOT_DIR / 'client_secrets.json'
        token_file = ROOT_DIR / 'token.json'

        flow = None
        if state and state in active_flows:
            flow = active_flows[state]
        elif active_flows:
            flow = list(active_flows.values())[-1]
        else:
            flow = Flow.from_client_secrets_file(
                str(secrets_file),
                scopes=SCOPES,
                redirect_uri='http://localhost:8770/'
            )

        try:
            flow.fetch_token(code=code)
            creds = flow.credentials
            with open(token_file, 'w', encoding='utf-8') as f:
                f.write(creds.to_json())
            channel = get_channel_info(creds)
            return {'ok': True, 'channel': channel}
        except Exception as e:
            raise HTTPException(500, f"Token exchange failed: {str(e)}")

    @app.post('/youtube/upload')
    def yt_upload(req: UploadReq):
        cooldown = get_cooldown_status(ROOT_DIR)
        if cooldown['active'] and not req.force:
            raise HTTPException(400, f"YouTube cooldown active until {cooldown['until_str']}: {cooldown['reason']}")

        target = (SAVED_DIR / req.filename).resolve()
        if not target.exists() or not target.is_file():
            raise HTTPException(404, "Saved clip file not found")

        creds, err = get_credentials(ROOT_DIR)
        if not creds or not creds.valid:
            raise HTTPException(401, "YouTube account not connected. Please connect first.")

        meta = build_youtube_metadata(ROOT_DIR, SAVED_DIR, req.filename, req.title or target.stem)
        title = meta['title']
        description = req.description or meta['description']
        tags = req.tags or meta['tags']
        privacy = req.privacy if req.privacy in ('public', 'unlisted', 'private') else 'public'

        import uuid
        task_id = str(uuid.uuid4())[:8]
        upload_tasks[task_id] = {
            'task_id': task_id,
            'filename': req.filename,
            'title': title,
            'status': 'starting',
            'progress': 0,
            'created_at': time.time(),
            'message': 'Preparing upload...'
        }

        th = threading.Thread(
            target=execute_upload,
            args=(task_id, ROOT_DIR, target, title, description, tags, privacy, req.publish_at),
            daemon=True
        )
        th.start()

        return {
            'ok': True,
            'task_id': task_id
        }

    @app.get('/youtube/upload-status/{task_id}')
    def yt_upload_status(task_id: str):
        task = upload_tasks.get(task_id)
        if not task:
            raise HTTPException(404, "Upload task not found")
        return task

    class BatchScheduleReq(BaseModel):
        clips: list
        force: bool = False

    @app.get('/youtube/auto-schedule-preview')
    def auto_schedule_preview(gap_hours: float = 6.0, count: int = 2):
        import publisher_scheduler
        quota = publisher_scheduler.scheduler.get_youtube_quota()
        remaining_slots = quota.get('remaining', 0)
        cooldown = get_cooldown_status(ROOT_DIR)
        policy = cooldown['policy']

        data = publisher_scheduler.scheduler._load_data()
        data_dir = ROOT_DIR / 'data'
        posted = set()
        existing_titles = []
        for x in data.get('history', []) + data.get('scheduled', []):
            if x.get('platform') == 'youtube':
                if x.get('video_filename'):
                    posted.add(x.get('video_filename'))
                if x.get('title'):
                    existing_titles.append(x.get('title'))

        min_bytes = int(float(policy.get('min_clip_size_mb', 4.5)) * 1024 * 1024)
        ranked = []
        for p in SAVED_DIR.glob('*.mp4'):
            if p.name.startswith('_') or p.name in posted:
                continue
            st = p.stat()
            if st.st_size < min_bytes:
                continue
            stem = p.stem
            raw_title = stem.rsplit(' - ', 1)[0] if ' - ' in stem else stem
            clean_title = sanitize_youtube_title(raw_title)
            if is_duplicate_youtube_title(clean_title, existing_titles):
                continue
            q_score = _score_clip_for_youtube(p, data_dir, raw_title)
            ranked.append({
                'filename': p.name,
                'title': re.sub(r'\s*#shorts\b', '', clean_title, flags=re.IGNORECASE).strip(),
                'clean_title': clean_title,
                'size_bytes': st.st_size,
                'created': st.st_mtime,
                'quality_score': round(q_score, 1),
            })

        ranked.sort(key=lambda x: (x['quality_score'], x['created']), reverse=True)
        unique_unposted = []
        chosen_titles = list(existing_titles)
        for cand in ranked:
            if is_duplicate_youtube_title(cand['clean_title'], chosen_titles):
                continue
            chosen_titles.append(cand['clean_title'])
            unique_unposted.append(cand)

        daily_cap = max(1, min(6, int(policy.get('daily_cap', 2))))
        effective_gap = max(float(gap_hours), float(policy.get('min_gap_hours', 6.0)))
        max_to_schedule = 0 if cooldown['active'] else min(remaining_slots, daily_cap, len(unique_unposted), count)

        planned = []
        now_dt = datetime.datetime.now(datetime.timezone.utc)
        start_dt = (now_dt + datetime.timedelta(hours=effective_gap)).replace(minute=0, second=0, microsecond=0)
        if (start_dt - now_dt).total_seconds() < 3600:
            start_dt += datetime.timedelta(hours=1)

        for i in range(max_to_schedule):
            clip = unique_unposted[i]
            jitter = _slot_jitter_minutes(clip['filename']) if policy.get('jitter_minutes', True) else 0
            target_dt = start_dt + datetime.timedelta(hours=i * effective_gap, minutes=jitter)
            target_iso = target_dt.strftime('%Y-%m-%dT%H:%M:%SZ')
            local_dt = target_dt.astimezone()
            local_str = local_dt.strftime('%b %d, %I:%M %p')
            size_mb = round(clip['size_bytes'] / (1024 * 1024), 1)

            planned.append({
                'order': i + 1,
                'filename': clip['filename'],
                'title': clip['title'],
                'size_mb': size_mb,
                'quality_score': clip['quality_score'],
                'publish_at': target_iso,
                'publish_at_local': local_str
            })

        return {
            'quota': quota,
            'cooldown_active': cooldown['active'],
            'cooldown_until': cooldown['paused_until'],
            'cooldown_until_str': cooldown['until_str'],
            'cooldown_reason': cooldown['reason'],
            'daily_cap': daily_cap,
            'effective_gap_hours': effective_gap,
            'can_schedule': (not cooldown['active']) and remaining_slots > 0 and len(planned) > 0,
            'remaining_quota': remaining_slots,
            'unposted_total': len(unique_unposted),
            'count': len(planned),
            'clips': planned
        }

    @app.post('/youtube/auto-schedule-batch')
    def auto_schedule_batch(req: BatchScheduleReq):
        if not req.clips:
            raise HTTPException(400, "No clips provided for batch schedule")

        cooldown = get_cooldown_status(ROOT_DIR)
        if cooldown['active'] and not req.force:
            raise HTTPException(
                400,
                f"YouTube upload cooldown is active until {cooldown['until_str']} ({cooldown['reason']}). Clear cooldown first to upload."
            )

        import publisher_scheduler
        quota = publisher_scheduler.scheduler.get_youtube_quota()
        if quota.get('remaining', 0) < len(req.clips):
            raise HTTPException(400, f"Quota exceeded: only {quota.get('remaining', 0)} uploads remaining today")

        import uuid
        batch_id = str(uuid.uuid4())[:8]
        batch_tasks[batch_id] = {
            'batch_id': batch_id,
            'status': 'starting',
            'progress': 0,
            'current_index': 0,
            'total': len(req.clips),
            'message': 'Initializing batch YouTube cloud upload...',
            'created_at': time.time(),
            'completed_clips': []
        }

        th = threading.Thread(
            target=execute_batch_upload,
            args=(batch_id, ROOT_DIR, SAVED_DIR, req.clips),
            daemon=True
        )
        th.start()
        return {'ok': True, 'batch_id': batch_id}

    @app.get('/youtube/batch-status/{batch_id}')
    def batch_status(batch_id: str):
        task = batch_tasks.get(batch_id)
        if not task:
            raise HTTPException(404, "Batch task not found")
        return task
