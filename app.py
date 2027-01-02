from flask import Flask, render_template, jsonify, request, Response, g
import json, os, re, secrets, threading, time, base64, io, hashlib
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from difflib import SequenceMatcher
from werkzeug.security import generate_password_hash, check_password_hash
from PIL import Image

app = Flask(__name__)
DATA_FILE = os.path.join(os.path.dirname(__file__), 'stryk_data.json')
# Sweden's UTC offset moves with DST (CEST/CET) across the season, so the matchday reminder
# below (the one place in this file comparing against a real local wall-clock time, rather than
# UTC or a pre-parsed ISO timestamp) needs an actual timezone, not a fixed offset.
STOCKHOLM_TZ = ZoneInfo('Europe/Stockholm')

@app.after_request
def add_sw_scope_header(response):
    """A service worker script served from /static/sw.js is, by default, only allowed to control
    pages under /static/ — the browser refuses a broader scope claim (see the frontend's
    { scope: '/' } registration) unless the server explicitly grants it via this header. Root
    cause of push subscriptions hanging forever at serviceWorker.ready: without this, the SW
    registered "successfully" but could never actually control the app's page at '/', so nothing
    was ever there for .ready to resolve to."""
    if request.path == '/static/sw.js':
        response.headers['Service-Worker-Allowed'] = '/'
    return response

# Web Push (see "Push notifications" in CLAUDE.md). Both keys come from a one-time-generated
# VAPID key pair set as Railway env vars — push sending no-ops quietly if they're not set,
# same pattern as GEMINI_API_KEY/get_gemini().
VAPID_PRIVATE_KEY = os.environ.get('VAPID_PRIVATE_KEY')
VAPID_PUBLIC_KEY = os.environ.get('VAPID_PUBLIC_KEY')
VAPID_CLAIM_EMAIL = os.environ.get('VAPID_CLAIM_EMAIL', 'mailto:admin@example.com')

_db = None

def get_db():
    global _db
    if _db is not None:
        return _db
    uri = os.environ.get('MONGODB_URI')
    if not uri:
        return None
    try:
        from pymongo import MongoClient
        client = MongoClient(uri, serverSelectionTimeoutMS=5000)
        client.admin.command('ping')
        _db = client.get_default_database()
        print('MongoDB connected')
    except Exception as e:
        print(f'MongoDB error: {e}')
    return _db

# Whose turn it is to upload — an explicit order set by the group, not derived from
# weeks-uploaded-so-far (that was fragile: deleting a test coupon or an off-cycle upload
# silently shifted whose turn was next). Index 0 = current turn.
DEFAULT_UPLOADER_ROTATION = ['tommy', 'olle', 'david', 'victor', 'gustav', 'martin']

def load_data():
    with open(DATA_FILE, 'r', encoding='utf-8') as f:
        fallback = json.load(f)
    db = get_db()
    if db is not None:
        doc = db.stryk_state.find_one({'_id': 'current'})
        if doc:
            doc.pop('_id')
            data = doc
        else:
            db.stryk_state.insert_one({'_id': 'current', **fallback})
            data = fallback
    else:
        data = fallback
    data.setdefault('uploader_rotation', DEFAULT_UPLOADER_ROTATION)
    data.setdefault('uploader_rotation_index', 0)
    # One-time self-healing default, same pattern as uploader_rotation above: grant david the
    # admin flag if nobody has it yet, rather than needing a manual DB migration. Only ever sets
    # it — never revokes an is_admin someone might deliberately grant to another user later.
    if not any(u.get('is_admin') for u in data.get('users', [])):
        for u in data.get('users', []):
            if u.get('username') == 'david':
                u['is_admin'] = True
    # Same self-healing idea, but per-user rather than a single group-wide flag — everyone needs
    # their own on/off value for goal notifications (see "Goal notifications" in CLAUDE.md).
    # Defaults to on for david, off for everyone else, but only the first time a user record is
    # seen without this field, so it never fights an admin's later change (including turning it
    # off for david himself).
    for u in data.get('users', []):
        if 'goal_notifications_enabled' not in u:
            u['goal_notifications_enabled'] = (u.get('username') == 'david')
    return data

def save_data(data):
    db = get_db()
    if db is not None:
        db.stryk_state.replace_one({'_id': 'current'}, {'_id': 'current', **data}, upsert=True)
    else:
        with open(DATA_FILE, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)

# Coupon photos are stored separately from the main stryk_state document, not embedded in
# week['rows'] etc — that single document is replaced wholesale on every save (including
# frequent, unrelated ones like a manual result tap), so piling image bytes into it would mean
# re-sending every stored photo over the wire on every such save, and risks hitting MongoDB's
# 16MB document cap after a season or two of accumulated coupons. Keyed by week id instead, in
# its own `stryk_images` collection (Mongo) or a local `coupon_images/` folder (JSON fallback).
COUPON_IMAGES_DIR = os.path.join(os.path.dirname(__file__), 'coupon_images')

def store_coupon_image(week_id, raw_bytes):
    """Re-encode to a bounded JPEG before persisting — phone screenshots can be several MB each,
    and this keeps per-image storage small across a season of accumulated coupons. Falls back to
    storing the original bytes if re-encoding fails for any reason (unusual format, corrupt data)
    rather than losing the upload entirely."""
    try:
        img = Image.open(io.BytesIO(raw_bytes))
        img.load()
        if img.mode != 'RGB':
            img = img.convert('RGB')
        max_w = 1400
        if img.width > max_w:
            img = img.resize((max_w, round(img.height * max_w / img.width)), Image.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format='JPEG', quality=82)
        jpeg_bytes = buf.getvalue()
    except Exception as e:
        print(f'store_coupon_image: re-encode failed, storing original bytes ({e})')
        jpeg_bytes = raw_bytes

    db = get_db()
    if db is not None:
        db.stryk_images.replace_one(
            {'_id': week_id},
            {'_id': week_id, 'image_base64': base64.b64encode(jpeg_bytes).decode('ascii'), 'mime_type': 'image/jpeg'},
            upsert=True,
        )
    else:
        os.makedirs(COUPON_IMAGES_DIR, exist_ok=True)
        with open(os.path.join(COUPON_IMAGES_DIR, f'{week_id}.jpg'), 'wb') as f:
            f.write(jpeg_bytes)

def get_coupon_image(week_id):
    """Returns (bytes, mime_type) or None if no photo was ever stored for this week (e.g. a week
    saved before this feature shipped)."""
    db = get_db()
    if db is not None:
        doc = db.stryk_images.find_one({'_id': week_id})
        if not doc:
            return None
        return base64.b64decode(doc['image_base64']), doc.get('mime_type', 'image/jpeg')
    path = os.path.join(COUPON_IMAGES_DIR, f'{week_id}.jpg')
    if not os.path.exists(path):
        return None
    with open(path, 'rb') as f:
        return f.read(), 'image/jpeg'

def delete_coupon_image(week_id):
    db = get_db()
    if db is not None:
        db.stryk_images.delete_one({'_id': week_id})
    else:
        path = os.path.join(COUPON_IMAGES_DIR, f'{week_id}.jpg')
        if os.path.exists(path):
            os.remove(path)

def find_user(data, username):
    username = (username or '').strip().lower()
    for u in data.get('users', []):
        if u.get('username', '').lower() == username:
            return u
    return None

# Human date instead of the Svenska Spel draw number ("v4970") in push notification text — the
# group finds a date immediately meaningful and the internal draw number not. Hand-rolled rather
# than relying on the OS locale (not guaranteed available in the Railway container), matching the
# frontend's own toLocaleDateString('sv-SE', {weekday:'short', day:'numeric', month:'short'})
# calls so the wording lines up between push text and the app itself.
_SV_WEEKDAYS = ['mån', 'tis', 'ons', 'tors', 'fre', 'lör', 'sön']
_SV_MONTHS = ['jan', 'feb', 'mar', 'apr', 'maj', 'jun', 'jul', 'aug', 'sep', 'okt', 'nov', 'dec']

def format_draw_date(dt):
    return f'{_SV_WEEKDAYS[dt.weekday()]} {dt.day} {_SV_MONTHS[dt.month - 1]}'

def week_date_label(rows, draw_number):
    """Earliest known kickoff among a week's rows, formatted for push text — falls back to the
    'v{draw_number}' label if no row has a usable match_start (e.g. every row's fuzzy-match
    failed at decode time), so the notification text never comes out broken."""
    starts = []
    for r in rows or []:
        s = r.get('match_start')
        if not s:
            continue
        try:
            starts.append(datetime.fromisoformat(s.replace('Z', '+00:00')))
        except Exception:
            continue
    if not starts:
        return f'v{draw_number}'
    return format_draw_date(min(starts))

PUSH_LOG_MAX = 50

def _log_push(log_target, title, body, tag, **extra):
    """Appends one entry to log_target['push_log'], capped to the last PUSH_LOG_MAX — the
    persisted record behind the Admin tab's "📜 Push-logg" card. Takes an explicit log_target
    rather than always using broadcast_push's own `data` param because several callers pass a
    throwaway {'users': [...]} dict there (to scope a send to one user or a chosen subset)
    instead of the real, about-to-be-saved data document — logging into that throwaway dict
    would just be silently lost the moment the request/cycle ends."""
    entry = {'at': datetime.now(timezone.utc).isoformat(), 'title': title, 'body': body, 'tag': tag, **extra}
    log = log_target.setdefault('push_log', [])
    log.append(entry)
    del log[:-PUSH_LOG_MAX]

def broadcast_push(data, title, body, tag=None, exclude_username=None, results_out=None, log_data=None):
    """Send a Web Push notification to every user with at least one stored subscription.
    Mutates data['users'][*]['push_subscriptions'] in place to drop subscriptions the push
    service reports as gone (404/410 — the browser unsubscribed, e.g. app uninstalled), so the
    caller should save_data(data) afterward if this returns True. No-ops quietly (returns False)
    if VAPID keys aren't configured, same as decode's get_gemini() pattern for GEMINI_API_KEY.
    `results_out`, if given a dict, gets populated {username: status_string} — added specifically
    so /api/admin/push-broadcast can surface real per-user delivery outcomes in its response
    instead of only an aggregate "would_reach_devices" count, which says a subscription was
    *stored* but nothing about whether it's actually still deliverable (a subscription can look
    fine server-side for a long time after the push service has silently revoked it, since that's
    only discovered on the next real send attempt — see "Push notifications" in CLAUDE.md for the
    history of subscriptions going silently stale). Other callers just omit it, unchanged.
    `log_data`, if given, is where the push-log entry (see _log_push()) is written instead of
    `data` — needed by every caller that passes a throwaway {'users': [...]} dict as `data` here,
    so the log entry still lands in the real document the caller actually saves. Callers that
    already pass their real data straight through can omit it; it then just defaults to `data`."""
    log_target = log_data if log_data is not None else data
    if not (VAPID_PRIVATE_KEY and VAPID_PUBLIC_KEY):
        print(f'broadcast_push: skipped "{title}" — VAPID_PRIVATE_KEY/VAPID_PUBLIC_KEY not configured')
        if results_out is not None:
            for user in data.get('users', []):
                results_out[user.get('username')] = 'VAPID keys not configured'
        _log_push(log_target, title, body, tag, skipped='VAPID keys not configured')
        return False
    from pywebpush import webpush, WebPushException
    changed = False
    sent, skipped_no_sub, users_reached = 0, [], 0
    for user in data.get('users', []):
        username = user.get('username')
        if exclude_username and (username or '').lower() == exclude_username.lower():
            if results_out is not None:
                results_out[username] = 'excluded (uploader)'
            continue
        subs = user.get('push_subscriptions') or []
        if not subs:
            skipped_no_sub.append(username)
            if results_out is not None:
                results_out[username] = 'no subscription on file'
            continue
        keep = []
        user_sent = user_dropped = user_failed = 0
        for sub in subs:
            try:
                webpush(
                    subscription_info=sub,
                    data=json.dumps({'title': title, 'body': body, 'tag': tag}),
                    vapid_private_key=VAPID_PRIVATE_KEY,
                    vapid_claims={'sub': VAPID_CLAIM_EMAIL},
                )
                keep.append(sub)
                sent += 1
                user_sent += 1
            except WebPushException as e:
                status = getattr(e.response, 'status_code', None)
                if status in (404, 410):
                    changed = True  # expired/unregistered subscription — drop it
                    user_dropped += 1
                    print(f'push subscription gone for {username} (status {status}) — dropping it')
                    continue
                user_failed += 1
                print(f'push send failed for {username}: {e}')
                keep.append(sub)  # transient error — keep it, don't discard on a whim
        if len(keep) != len(subs):
            user['push_subscriptions'] = keep
        if user_sent:
            users_reached += 1
        if results_out is not None:
            if user_sent:
                results_out[username] = f'sent ({user_sent}/{len(subs)} device(s))'
            elif user_dropped and not user_failed:
                results_out[username] = f'subscription expired ({user_dropped} dropped) — needs to reopen the app'
            else:
                results_out[username] = f'send failed ({user_failed}) — see server logs'
    print(f'broadcast_push: "{title}" — sent to {sent} subscription(s), no subscription on file for {skipped_no_sub or "none"}')
    _log_push(log_target, title, body, tag, devices_sent=sent, users_reached=users_reached, users_no_sub=len(skipped_no_sub))
    return changed

def check_first_match_notifications(data):
    """Fires a 'first match started' push exactly once per week, the first time we notice its
    earliest kickoff has passed. Checked purely against wall-clock time vs each row's already-
    known match_start — doesn't need live draw data, so it works even if nobody's browser is
    open to poll anything."""
    changed = False
    now = datetime.now(timezone.utc)
    for week in data.get('weeks', []):
        if week.get('first_match_notified'):
            continue
        starts = [r.get('match_start') for r in (week.get('rows') or []) if r.get('match_start')]
        if not starts:
            continue
        try:
            earliest = min(datetime.fromisoformat(s.replace('Z', '+00:00')) for s in starts)
        except Exception:
            continue
        if now >= earliest:
            week['first_match_notified'] = True
            changed = True
            product = week.get('product', 'stryktipset')
            broadcast_push(
                data,
                title='🔥 Nu jävlar kör vi!',
                body=f'{PRODUCT_LABELS.get(product, product)} {format_draw_date(earliest)} har dragit igång — {week.get("uploaded_by") or "Någons"}s kupong sätts på prov!',
                tag=f'first-match-{week["id"]}',
            )
    return changed

def check_settlement_notifications(data):
    """Fires a 'coupon fully settled' push exactly once per week. Checked directly against each
    week's own cached draw events (sport_event_status), not the frontend-derived settled_result
    field — that one only gets written when someone's browser is actually open to compute it, so
    relying on it here would mean this notification might never fire if nobody happens to be
    looking at the app when the last match ends."""
    changed = False
    for week in data.get('weeks', []):
        if week.get('fully_settled_notified'):
            continue
        rows = week.get('rows') or []
        if not rows:
            continue
        product = week.get('product', 'stryktipset')
        draw = _draw_cache.get(product, {}).get(week.get('draw_number'))
        if not draw:
            continue
        events_by_id = {ev['match_id']: ev for ev in draw.get('events', []) if ev.get('match_id')}
        all_finished = all(
            (ev := events_by_id.get(r.get('match_id'))) and _looks_finished(ev)
            for r in rows
        )
        if all_finished:
            week['fully_settled_notified'] = True
            changed = True
            broadcast_push(
                data,
                title='Kupongen är avgjord',
                body=f'{PRODUCT_LABELS.get(product, product)} {week_date_label(rows, week.get("draw_number"))} är klar — dags att kolla resultatet!',
                tag=f'settled-{week["id"]}',
            )
    return changed

# The group currently only actually plays Stryktipset — Europatipset support exists in case they
# ever want to (decode auto-detection, display, everything else stays fully product-generic) —
# but Svenska Spel always has *some* Europatipset draw open, so looping the upload reminder over
# every PRODUCTS entry would nag whoever's on rotation about a coupon nobody intends to upload,
# every single week. Reminders specifically are scoped to just this list; nothing else is.
REMINDER_PRODUCTS = ('stryktipset',)

def check_upload_reminder_notifications(data):
    """Reminds whoever's currently at the front of the upload rotation to upload the coupon for
    a product's current draw — twice: a nudge at 2h-before-close, a more urgent one at 1h-before-
    close, each sent only if nobody's uploaded a coupon for that exact draw yet by the time the
    threshold is crossed (checking again at send-time, not just once — an upload between the two
    thresholds correctly cancels the second one). This only ever concerns the single currently-
    open draw per product, so 'whose turn' is simply whoever uploader_rotation currently points
    at — no need to project the schedule forward. One-shot per (product, draw_number, tier) via
    data['upload_reminders_sent'], mirroring the week-level *_notified flags used elsewhere."""
    changed = False
    now = datetime.now(timezone.utc)
    rotation = data.get('uploader_rotation') or []
    if not rotation:
        return False
    idx = data.get('uploader_rotation_index', 0) % len(rotation)
    user = find_user(data, rotation[idx])
    if not user:
        return False
    sent = data.setdefault('upload_reminders_sent', {})

    for product in REMINDER_PRODUCTS:
        draw = current_draw(product)
        if not draw or not draw.get('draw_number') or not draw.get('reg_close_time'):
            continue
        draw_number = draw['draw_number']
        has_coupon = any(
            w.get('product', 'stryktipset') == product and w.get('draw_number') == draw_number
            for w in data.get('weeks', [])
        )
        if has_coupon:
            continue
        try:
            close_time = datetime.fromisoformat(draw['reg_close_time'].replace('Z', '+00:00'))
        except Exception:
            continue
        hours_left = (close_time - now).total_seconds() / 3600
        key = f'{product}-{draw_number}'
        tiers_sent = sent.setdefault(key, [])
        date_label = format_draw_date(close_time)

        if hours_left <= 2 and '2h' not in tiers_sent:
            tiers_sent.append('2h')
            changed = True
            broadcast_push(
                {'users': [user]},
                title='⏰ 2 timmar kvar!',
                body=f'Du är på tur att ladda upp {PRODUCT_LABELS.get(product, product)} {date_label} — glöm inte kupongen!',
                tag=f'reminder-2h-{key}',
                log_data=data,
            )
        if hours_left <= 1 and '1h' not in tiers_sent:
            tiers_sent.append('1h')
            changed = True
            broadcast_push(
                {'users': [user]},
                title='🚨 SISTA CHANSEN — 1 timme kvar!',
                body=f'{PRODUCT_LABELS.get(product, product)} {date_label} stänger snart och ingen kupong är uppladdad än. Ladda upp NU!',
                tag=f'reminder-1h-{key}',
                log_data=data,
            )
    return changed

# One nudge text per week, picked off draw_number rather than randomly — asked for directly
# ("du får gärna byta lite vad man skriver varje vecka") so the matchday reminder below doesn't
# read as the exact same canned line every single round, while still being the same deterministic
# choice if a cycle happens to check twice around the trigger moment.
MATCHDAY_REMINDER_VARIANTS = (
    ('🔥 Nu närmar det sig!', '13 idag — {name} har kupongen på sitt bord!'),
    ('⏳ Strax avspark!', 'Stryktipset kör idag — {name} fixar kupongen åt oss!'),
    ('📢 Dagens påminnelse', '13 matcher idag, {name} har koll på läget!'),
    ('🎯 Snart smäller det!', 'Matchdag! {name} har ordnat dagens kupong.'),
    ('⚽ Idag är det dags!', '13 rätt väntar — tack {name} för kupongen!'),
    ('🔥 Helgens stora dag!', 'Stryktipset idag — {name} håller i kupongen!'),
)

def check_matchday_reminder_notifications(data):
    """Fires one broadcast push at 14:00 Swedish local time on Stryktipset's match day (the same
    calendar day its current draw's betting closes) — unlike the upload-reminder tiers above,
    this isn't gated on whether a coupon's been uploaded yet. Goes to everyone with push enabled
    (a plain broadcast_push() call already only reaches users with a stored subscription) —
    whoever's named in the text is not specially targeted. One-shot per draw_number via
    data['matchday_reminder_sent']."""
    draw = current_draw('stryktipset')
    if not draw or not draw.get('draw_number') or not draw.get('reg_close_time'):
        return False
    draw_number = draw['draw_number']
    sent = data.setdefault('matchday_reminder_sent', [])
    if draw_number in sent:
        return False
    try:
        close_time = datetime.fromisoformat(draw['reg_close_time'].replace('Z', '+00:00'))
    except Exception:
        return False
    close_local = close_time.astimezone(STOCKHOLM_TZ)
    now_local = datetime.now(timezone.utc).astimezone(STOCKHOLM_TZ)
    fire_at = close_local.replace(hour=14, minute=0, second=0, microsecond=0)
    if now_local.date() != close_local.date() or now_local < fire_at:
        return False

    # Bug fixed: named the WRONG person whenever today's coupon had already been uploaded
    # before 14:00. uploader_rotation_index advances the instant a coupon is saved
    # (advanceUploaderRotation()), so a plain rotation[idx] lookup here was reading who's up
    # NEXT, not who actually uploaded today's coupon — same root cause already fixed once for
    # renderUploaderSchedule()'s "today" row (see Data model notes). Fix: if today's draw
    # already has a coupon, name its actual uploader (week.uploaded_by) instead of the
    # rotation pointer, which only still reflects "today" while nobody's uploaded yet.
    existing_week = next(
        (w for w in data.get('weeks', [])
         if w.get('product', 'stryktipset') == 'stryktipset' and w.get('draw_number') == draw_number),
        None,
    )
    if existing_week and existing_week.get('uploaded_by'):
        name = existing_week['uploaded_by']
    else:
        rotation = data.get('uploader_rotation') or []
        name = None
        if rotation:
            idx = data.get('uploader_rotation_index', 0) % len(rotation)
            user = find_user(data, rotation[idx])
            name = user.get('display_name') if user else None
        name = name or 'Någon'

    sent.append(draw_number)
    title, body_template = MATCHDAY_REMINDER_VARIANTS[draw_number % len(MATCHDAY_REMINDER_VARIANTS)]
    broadcast_push(
        data,
        title=title,
        body=body_template.format(name=name),
        tag=f'matchday-reminder-{draw_number}',
    )
    return True

def next_scheduled_pushes(data):
    """Best-effort preview of upcoming *time-based* automatic pushes (matchday reminder, the
    upload-reminder tiers) for the Admin tab's "När går nästa push ut?" line — asked for directly.
    The other three automatic triggers (first match started, fully settled, goal notifications)
    are condition-driven off live match state, not a fixed clock time, so there's no single "next
    at" instant to show for them; they're deliberately left out rather than showing something
    misleading. Mirrors the exact trigger conditions in check_matchday_reminder_notifications()/
    check_upload_reminder_notifications() above but only *reads* data — never mutates or sends
    anything, so it's safe to call on every admin-overview request."""
    now = datetime.now(timezone.utc)
    upcoming = []
    draw = current_draw('stryktipset')
    if not draw or not draw.get('draw_number') or not draw.get('reg_close_time'):
        return upcoming
    draw_number = draw['draw_number']
    try:
        close_time = datetime.fromisoformat(draw['reg_close_time'].replace('Z', '+00:00'))
    except Exception:
        return upcoming

    if draw_number not in (data.get('matchday_reminder_sent') or []):
        close_local = close_time.astimezone(STOCKHOLM_TZ)
        fire_at = close_local.replace(hour=14, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
        if fire_at > now:
            upcoming.append({'label': 'Matchdagspåminnelse (14:00)', 'at': fire_at.isoformat()})

    has_coupon = any(
        w.get('product', 'stryktipset') == 'stryktipset' and w.get('draw_number') == draw_number
        for w in data.get('weeks', [])
    )
    if not has_coupon:
        tiers_sent = (data.get('upload_reminders_sent') or {}).get(f'stryktipset-{draw_number}', [])
        for hours, tier, label in ((2, '2h', 'Uppladdningspåminnelse (2h kvar)'), (1, '1h', 'Uppladdningspåminnelse (1h kvar)')):
            if tier in tiers_sent:
                continue
            fire_at = close_time - timedelta(hours=hours)
            if fire_at > now:
                upcoming.append({'label': label, 'at': fire_at.isoformat()})

    upcoming.sort(key=lambda e: e['at'])
    return upcoming

def public_data(data):
    """Strip password hashes before this ever reaches the client. last_login rides along here
    too — the frontend only ever renders the logged-in user's own value (see renderMyLastLogin
    in index.html), not shown for anyone else, even though it's technically present for all
    users in this response (same trust level as the rest of this friend-app's session model)."""
    return {
        **data,
        'users': [
            {
                'username': u.get('username'),
                'display_name': u.get('display_name'),
                'must_change_password': u.get('must_change_password', False),
                'last_login': u.get('last_login'),
                'is_admin': u.get('is_admin', False),
            }
            for u in data.get('users', [])
        ],
    }


# ── SVENSKA SPEL DRAW DATA ──
# Both Stryktipset and Europatipset live on the same API family/shape — just a different
# product slug in the URL — so one fetch_draw() serves both, cached separately per product.

PRODUCTS = ('stryktipset', 'europatipset')

# {product: {draw_number: draw_dict}} — NOT a single "current draw" per product. A product can
# have an older, not-yet-fully-settled week whose draw_number differs from whatever's currently
# open for betting (e.g. Wednesday's Europatipset draw is still being tracked while a new one has
# already opened by the weekend) — each needs its own independently-kept-fresh cache entry, found
# the hard way: once a newer draw opened, the app silently stopped updating the older one's
# results entirely (findEvent() found nothing, so isFinished()/settled_result froze mid-draw).
_draw_cache = {p: {} for p in PRODUCTS}
_current_draw_number = {p: None for p in PRODUCTS}
_last_scraped = {p: None for p in PRODUCTS}

def parse_odds(val):
    if not val:
        return None
    try:
        return float(str(val).replace(',', '.'))
    except Exception:
        return None

# Confirmed against a real live match (Ljungskile-Norrby, SecondHalf): Svenska Spel's draws API
# carries no match-clock/minute field at all — every key extract_live_minute() used to guess at
# (matchClock, clock, minute, etc., plus a nested liveData/live dict) is genuinely absent. Only
# statusId/sportEventStatus (coarse period: NotStarted/FirstHalf/Halftime/SecondHalf/Ended) and
# statusTime (when that status last changed) exist. The frontend now estimates a "80'"-style
# minute client-side from match_start (first-half kickoff) / status_time (second-half kickoff,
# i.e. when sportEventStatus last flipped to SecondHalf) instead — see estimateMinute() in
# templates/index.html. status_time is exposed for that; extract_live_minute() is gone.

def _last_saved_draw_number(product):
    """Cold-start fallback for fetch_draw()'s closed/live-draw case: this process's in-memory
    cache is empty (fresh start or redeploy), so fall back to whatever draw number the most
    recently saved coupon for this product used — reliable since a coupon only ever gets
    uploaded for the currently open/just-closed draw."""
    try:
        weeks = [w for w in load_data().get('weeks', []) if w.get('product', 'stryktipset') == product]
        if not weeks:
            return None
        return max((w.get('draw_number') for w in weeks if w.get('draw_number')), default=None)
    except Exception as e:
        print(f'_last_saved_draw_number error ({product}): {e}')
        return None

def _parse_draw(d, product):
    events = []
    for ev in d.get('drawEvents', []):
        m = ev.get('match', {}) or {}
        participants = m.get('participants', []) or []
        home = next((p.get('name', '') for p in participants if p.get('type') == 'home'), '')
        away = next((p.get('name', '') for p in participants if p.get('type') == 'away'), '')
        odds = ev.get('odds', {}) or {}
        events.append({
            'row_num': ev.get('eventNumber'),
            'match_id': m.get('matchId'),
            'home': home,
            'away': away,
            'league': (m.get('league') or {}).get('name', ''),
            'match_start': m.get('matchStart'),
            'status': m.get('status'),
            'sport_event_status': m.get('sportEventStatus'),
            'status_time': m.get('statusTime'),
            'result': m.get('result'),
            'odds_1': parse_odds(odds.get('one')),
            'odds_x': parse_odds(odds.get('x')),
            'odds_2': parse_odds(odds.get('two')),
        })
    events.sort(key=lambda x: x['row_num'] or 0)
    return {
        'product': product,
        'draw_number': d.get('drawNumber'),
        'draw_state': d.get('drawState'),
        'reg_close_time': d.get('regCloseTime'),
        'current_net_sale': d.get('currentNetSale'),
        'events': events,
    }

def fetch_draw(product='stryktipset', draw_number=None):
    """Pull a draw (matches, odds, live status) for the given product from Svenska Spel's public
    draws API — no auth needed. draw_number=None means 'whichever draw is currently open for
    betting' (via the list endpoint) and also updates _current_draw_number[product]; a specific
    draw_number fetches that exact draw directly, which keeps working after it's closed/superseded
    by a newer current draw — needed so an older not-yet-fully-settled week keeps getting fresh
    live/final data instead of freezing the moment a new draw opens."""
    if product not in PRODUCTS:
        product = 'stryktipset'
    import requests as req
    try:
        if draw_number is None:
            r = req.get(f'https://api.spela.svenskaspel.se/draw/1/{product}/draws',
                         params={'numberOfDraws': 1},
                         headers={'User-Agent': 'Mozilla/5.0'}, timeout=15)
            r.raise_for_status()
            draws = (r.json() or {}).get('draws') or []
            if not draws:
                # Confirmed live during a real Europatipset window: this "current draws" list goes
                # empty the moment a draw closes for betting — even while its matches are actively
                # being played. Fall back to whatever we already know is current, or (cold start /
                # after a redeploy wipes the in-memory cache) the most recently saved coupon.
                fallback = _current_draw_number[product] or _last_saved_draw_number(product)
                if not fallback:
                    return None
                return fetch_draw(product, draw_number=fallback)
            parsed = _parse_draw(draws[0], product)
            _current_draw_number[product] = parsed['draw_number']
        else:
            r = req.get(f'https://api.spela.svenskaspel.se/draw/1/{product}/draws/{draw_number}',
                         headers={'User-Agent': 'Mozilla/5.0'}, timeout=15)
            r.raise_for_status()
            d = (r.json() or {}).get('draw')
            if d is None:
                return _draw_cache[product].get(draw_number)
            parsed = _parse_draw(d, product)

        _draw_cache[product][parsed['draw_number']] = parsed
        _last_scraped[product] = datetime.now(timezone.utc)
        print(f"{product}: fetched draw {parsed['draw_number']} with {len(parsed['events'])} matches")
        return parsed
    except Exception as e:
        print(f'Draw fetch error ({product}, draw_number={draw_number}): {e}')
        fallback_number = draw_number if draw_number is not None else _current_draw_number[product]
        return _draw_cache[product].get(fallback_number) if fallback_number else None

def current_draw(product):
    """The draw currently cached as 'open for betting' for this product, fetching fresh if we
    don't have one yet."""
    dn = _current_draw_number.get(product)
    if dn and dn in _draw_cache.get(product, {}):
        return _draw_cache[product][dn]
    return fetch_draw(product)

# {product: {draw_number: result_dict}} — same reasoning as _draw_cache: multiple draws per
# product can be relevant at once (an older still-active week alongside a newer open one).
_result_cache = {p: {} for p in PRODUCTS}

def _persist_official_result(product, draw_number, result):
    """Once Svenska Spel finalizes a result, it never changes again — so once fetched, it's
    written onto the matching week(s) in the real data store, not just kept in the in-memory
    _result_cache (which is wiped by every redeploy, forcing a re-fetch from Svenska Spel for no
    reason). Asked for directly: avoid re-hitting Svenska Spel for a result we already have."""
    try:
        data = load_data()
        changed = False
        for w in data.get('weeks', []):
            if w.get('product', 'stryktipset') == product and w.get('draw_number') == draw_number:
                if w.get('official_result') != result:
                    w['official_result'] = result
                    changed = True
        if changed:
            save_data(data)
    except Exception as e:
        print(f'_persist_official_result error ({product}, draw {draw_number}): {e}')

def _warm_result_cache_from_storage():
    """Pre-loads _result_cache from whatever's already persisted on weeks (see
    _persist_official_result()) at process start, so GET /api/draw can answer with a result
    immediately after a redeploy instead of waiting for the next background_poller() cycle to
    re-derive something that was already known before the restart."""
    try:
        data = load_data()
        for w in data.get('weeks', []):
            result = w.get('official_result')
            dn = w.get('draw_number')
            product = w.get('product', 'stryktipset')
            if result and dn and product in PRODUCTS:
                _result_cache[product][dn] = result
    except Exception as e:
        print(f'_warm_result_cache_from_storage error: {e}')

_warm_result_cache_from_storage()

def fetch_result(product, draw_number):
    """Once Svenska Spel fully finalizes a draw (all matches done + verified — this can lag
    kickoff-to-kickoff by hours), a dedicated /result endpoint appears with the official 1/X/2
    outcome per match (no score-guessing needed) plus the real payout distribution (winners +
    kronor per row for 10/11/12/13 rätt). Confirmed against a real past draw (4969): 404s until
    finalized, so a 404 here just means 'not settled yet', not an error."""
    if product not in PRODUCTS or not draw_number:
        return None
    cached = _result_cache[product].get(draw_number)
    if cached:
        return cached
    import requests as req
    try:
        r = req.get(f'https://api.spela.svenskaspel.se/draw/1/{product}/draws/{draw_number}/result',
                     headers={'User-Agent': 'Mozilla/5.0'}, timeout=15)
        if r.status_code == 404:
            return cached
        r.raise_for_status()
        result = (r.json() or {}).get('result') or {}

        outcomes = {}
        for ev in result.get('events', []):
            match_id = ev.get('matchId')
            outcome = ev.get('outcome')
            if match_id and outcome:
                outcomes[str(match_id)] = outcome

        distribution = []
        for tier in result.get('distribution', []):
            win_div = tier.get('winDiv')
            if win_div is None:
                continue
            distribution.append({
                'correct': 13 - win_div,  # winDiv 0 == 13 rätt, 1 == 12 rätt, etc. (observed on draw 4969)
                'winners': tier.get('winners'),
                'amount': parse_odds(tier.get('amount')),
            })
        distribution.sort(key=lambda t: -t['correct'])

        if not outcomes and not distribution:
            return cached

        _result_cache[product][draw_number] = {
            'draw_number': draw_number,
            'outcomes': outcomes,
            'distribution': distribution,
        }
        print(f"{product}: fetched final result for draw {draw_number} ({len(outcomes)} outcomes, {len(distribution)} payout tiers)")
        _persist_official_result(product, draw_number, _result_cache[product][draw_number])
    except Exception as e:
        print(f'Result fetch error ({product}, draw {draw_number}): {e}')
        return cached
    return _result_cache[product][draw_number]

LIVE_POLL_SECONDS = 20
# Backed off from 90s — no match is actually live yet (or all are done), and the manual 🔄 button
# already covers "I want fresh data right now", so there's no need to hit Svenska Spel's API this
# often just to sit idle before kickoff (or after full-time, waiting on result finalization).
IDLE_POLL_SECONDS = 600

def has_live_match(draw):
    """Best-effort: a match counts as 'live' if it has kicked off but neither its
    sportEventStatus nor status string indicates it's finished. Used only to decide
    polling speed, so false positives just mean we poll a bit more than strictly needed."""
    if not draw:
        return False
    now = datetime.now(timezone.utc)
    for ev in draw.get('events', []):
        start = ev.get('match_start')
        if not start:
            continue
        try:
            start_dt = datetime.fromisoformat(start.replace('Z', '+00:00'))
        except Exception:
            continue
        if start_dt > now:
            continue
        if _looks_finished(ev):
            continue
        return True
    return False

def _looks_finished(ev):
    s = (ev.get('sport_event_status') or '').lower()
    st = (ev.get('status') or '').lower()
    return any(k in s for k in ('end', 'finish', 'final')) or any(k in st for k in ('avslutad', 'slut'))

# Python ports of isLive()/isInterrupted()/currentScore()/deriveResultSign()/estimateMinute() in
# templates/index.html — goal detection (see check_goal_notifications below) needs the exact same
# "is this actually live right now" and "what's the live score" logic the frontend already uses,
# not a second, subtly different reimplementation that could disagree with what's shown on-screen.
def _is_live(ev):
    if not ev or _looks_finished(ev):
        return False
    match_start = ev.get('match_start')
    if match_start:
        try:
            if datetime.fromisoformat(match_start.replace('Z', '+00:00')) > datetime.now(timezone.utc):
                return False
        except Exception:
            pass
    s = (ev.get('sport_event_status') or '').lower()
    st = (ev.get('status') or '').lower()
    if s == 'notstarted' or 'inte startat' in st:
        return False
    return bool(re.search(r'live|inprogress|\bstarted\b|half|interrupted|suspended|abandoned', s)) or \
        bool(re.search(r'pågår|paus|avbruten', st))

def _is_interrupted(ev):
    s = (ev.get('sport_event_status') or '').lower()
    st = (ev.get('status') or '').lower()
    return bool(re.search(r'interrupted|suspended|abandoned', s)) or 'avbruten' in st

def _current_score(ev):
    res = ev.get('result') if ev else None
    if not res or not isinstance(res, list):
        return None
    entry = next((r for r in res if r.get('sportEventResultType') == 'Current'), res[0] if res else None)
    if not entry or entry.get('home') is None or entry.get('away') is None:
        return None
    try:
        return int(entry['home']), int(entry['away'])
    except (TypeError, ValueError):
        return None

def _derive_result_sign(ev):
    res = ev.get('result') if ev else None
    if not res or not isinstance(res, list):
        return None
    entry = (next((r for r in res if r.get('sportEventResultType') == 'Current'), None)
             or next((r for r in res if r.get('sportEventResultType') == 'Fulltime'), None)
             or (res[-1] if res else None))
    if not entry or entry.get('home') is None or entry.get('away') is None:
        return None
    try:
        h, a = int(entry['home']), int(entry['away'])
    except (TypeError, ValueError):
        return None
    if h > a:
        return '1'
    if h < a:
        return '2'
    return 'X'

def _estimate_minute(ev):
    status = (ev.get('sport_event_status') or '').lower()
    if status == 'halftime':
        return 'Paus'
    if status not in ('firsthalf', 'secondhalf'):
        return None
    period_start_raw = ev.get('match_start') if status == 'firsthalf' else ev.get('status_time')
    if not period_start_raw:
        return None
    try:
        period_start = datetime.fromisoformat(period_start_raw.replace('Z', '+00:00'))
    except Exception:
        return None
    base_minute = 0 if status == 'firsthalf' else 45
    cap = 45 if status == 'firsthalf' else 90
    elapsed_minutes = int((datetime.now(timezone.utc) - period_start).total_seconds() // 60)
    minute = min(cap, base_minute + max(0, elapsed_minutes))
    return f"{minute}'"

# match_id -> (home, away) — in-memory only, not persisted. A restart mid-match just means the
# next poll re-seeds the baseline without firing (see check_goal_notifications), a one-time,
# acceptable miss rather than something worth the complexity of persisting.
_last_known_score = {}

# A detected goal waits here (up to GOAL_SCORER_WAIT_S) for ESPN to name the scorer before the
# push goes out — asked for directly ("lägg till målgörare i pushnotisen"). Svenska Spel's API
# only has the score; ESPN (see "MATCH EVENTS" further down) can lag it by up to a minute or so.
# In-memory like _last_known_score: a restart mid-wait just drops that one push.
GOAL_SCORER_WAIT_S = 90
_pending_goals = {}  # match_id -> {prev, score, detected_at, minute}
_announced_goals = {}  # match_id -> {(minute, player)} of ESPN goal entries already named in a push

def _bold_digits(value):
    """Push bodies are plain text, so 'bold' means Unicode Mathematical Sans-Serif Bold digits
    (U+1D7EC..) — asked for: the scoring team's new number in bold."""
    return ''.join(chr(0x1D7EC + int(c)) if c.isdigit() else c for c in str(value))

def _goal_scorers(week, row, prev, score):
    """The ESPN goal entries for the goals between prev and score. [] = ESPN doesn't have this
    match (send without names right away); None = ESPN hasn't caught up yet (keep waiting)."""
    try:
        ev = find_espn_event(week, row)
        if not ev:
            return []
        timeline = espn_match_events(ev, max_age=10)
    except Exception as e:
        print(f'goal push: ESPN lookup failed for {row.get("home")} - {row.get("away")} ({e})')
        return None
    goals = [e for e in timeline.get('events', []) if e.get('kind') == 'goal']
    new = sum(score) - sum(prev)
    # "Caught up" = ESPN's own score has reached ours (falls back to counting its goal list). Using
    # the score rather than the list length means one goal ESPN never lists doesn't make every
    # later goal in that match wait out the timeout too.
    try:
        espn_total = int(timeline['home']['score']) + int(timeline['away']['score'])
    except (KeyError, TypeError, ValueError):
        espn_total = len(goals)
    if espn_total < sum(score):
        return None
    # Only goals no earlier push has named yet — so a goal ESPN never lists gets no name rather
    # than the previous scorer's name a second time.
    announced = _announced_goals.setdefault(row.get('match_id'), set())
    fresh = [g for g in goals if (g.get('minute'), g.get('player')) not in announced]
    picked = fresh[-new:] if new > 0 else []
    announced.update((g.get('minute'), g.get('player')) for g in picked)
    return picked

def _starts_in_future(match_start):
    try:
        return bool(match_start) and datetime.fromisoformat(match_start.replace('Z', '+00:00')) > datetime.now(timezone.utc)
    except ValueError:
        return False

def _current_correct(week):
    """How many rows are right *right now* — the same rule as the app's Rätt count
    (buildWeekRows() in templates/index.html): a settled row counts by its result, a started or
    finished match by its current/final sign (the official outcome once published), and a match
    that hasn't kicked off yet counts as right if we have X on it, since 0-0 is an X until
    something changes (asked for directly)."""
    product = week.get('product', 'stryktipset')
    dn = week.get('draw_number')
    events_by_id = {ev['match_id']: ev for ev in (_draw_cache.get(product, {}).get(dn) or {}).get('events', [])
                    if ev.get('match_id')}
    official = ((_result_cache.get(product) or {}).get(dn) or {}).get('outcomes') or {}
    correct = 0
    for row in week.get('rows') or []:
        picks = row.get('picks') or []
        ev = events_by_id.get(row.get('match_id'))
        if row.get('settled_result'):
            sign = row['settled_result']
        elif ev and (_looks_finished(ev) or _is_live(ev)):
            sign = official.get(str(row.get('match_id'))) or _derive_result_sign(ev)
        elif ev or _starts_in_future(row.get('match_start')):
            sign = 'X'  # not started yet: counts as right only if we have X on it
        else:
            sign = None  # no draw data and no future kickoff: unknown, don't count it
        if sign and sign in picks:
            correct += 1
    return correct

def _send_goal_push(data, recipients, week, row, pending, scorers):
    prev, score = pending['prev'], pending['score']
    teams = []
    if score[0] > prev[0]:
        teams.append(row.get('home') or 'Hemmalaget')
    if score[1] > prev[1]:
        teams.append(row.get('away') or 'Bortalaget')
    home_txt = _bold_digits(score[0]) if score[0] > prev[0] else str(score[0])
    away_txt = _bold_digits(score[1]) if score[1] > prev[1] else str(score[1])
    sign = ('1' if score[0] > score[1] else '2' if score[1] > score[0] else 'X')
    picks = ', '.join(row.get('picks') or [])
    line = f'{row.get("home")} - {row.get("away")}: {home_txt}-{away_txt} ({sign})'
    if scorers:
        parts = []
        for g in scorers:
            part = f'{g.get("player") or "?"} {g.get("minute") or ""}'.strip()
            if g.get('note'):
                part += f' ({g["note"]})'
            elif g.get('assist'):
                part += f' (assist {g["assist"]})'
            parts.append(part)
        body = f'⚽ {", ".join(parts)}\n{line} — Ni har bettat: {picks}'
    else:
        minute = pending.get('minute') or ''
        body = f'{line}{" · " + minute if minute else ""} — Ni har bettat: {picks}'
    body += f'\n📊 {_current_correct(week)} rätt just nu'
    return broadcast_push(
        recipients,
        title=f'⚽ Mål för {" och ".join(teams)}!',
        body=body,
        tag=f'goal-{row.get("match_id")}-{score[0]}-{score[1]}',
        log_data=data,
    )

def check_goal_notifications(data):
    """Detects a score change since the last poll for any row in an active (not-yet-fully-
    settled) week and queues a goal alert for whoever has goal_notifications_enabled. Each cycle
    the queue is flushed once ESPN names the scorer(s), or after GOAL_SCORER_WAIT_S without them.
    The push names the match, the scorer(s) with ESPN's minute, the score with the scoring team's
    number in bold, the 1X2 sign and what we bet on that row. A goal taken back (VAR) before the
    push went out cancels it. Returns True whenever a push was sent (its push_log entry, and any
    dropped subscription, need saving) — the caller should save_data(data) if so."""
    changed = False
    recipients = {'users': [u for u in data.get('users', []) if u.get('goal_notifications_enabled')]}
    if not recipients['users']:
        _pending_goals.clear()
        return False
    rows_by_key = {}
    for week in data.get('weeks', []):
        rows = week.get('rows') or []
        if not rows or all(r.get('settled_result') for r in rows):
            continue  # already fully settled — nothing live left to watch
        product = week.get('product', 'stryktipset')
        draw = _draw_cache.get(product, {}).get(week.get('draw_number'))
        events_by_id = {ev['match_id']: ev for ev in (draw or {}).get('events', []) if ev.get('match_id')}
        for row in rows:
            match_id = row.get('match_id')
            if not match_id:
                continue
            rows_by_key[match_id] = (week, row)
            ev = events_by_id.get(match_id)
            if not ev or not _is_live(ev) or _is_interrupted(ev):
                continue
            score = _current_score(ev)
            if not score:
                continue
            prev = _last_known_score.get(match_id)
            _last_known_score[match_id] = score
            if prev is None or score == prev:
                continue  # first sighting (seed baseline, don't fire retroactively) or unchanged
            pending = _pending_goals.get(match_id)
            if pending:
                if sum(score) <= sum(pending['prev']):
                    del _pending_goals[match_id]  # the goal was taken back before we announced it
                    continue
                pending['score'] = score  # another goal (or a correction) while still waiting
                pending['minute'] = _estimate_minute(ev) or ''
                continue
            if score[0] <= prev[0] and score[1] <= prev[1]:
                continue  # a total went down (e.g. a VAR-overturned goal) — not a goal to announce
            _pending_goals[match_id] = {'prev': prev, 'score': score, 'detected_at': time.monotonic(),
                                        'minute': _estimate_minute(ev) or ''}

    for match_id, pending in list(_pending_goals.items()):
        if match_id not in rows_by_key:
            del _pending_goals[match_id]  # week settled or deleted meanwhile
            continue
        week, row = rows_by_key[match_id]
        scorers = _goal_scorers(week, row, pending['prev'], pending['score'])
        if scorers is None and time.monotonic() - pending['detected_at'] < GOAL_SCORER_WAIT_S:
            continue  # ESPN hasn't got the scorer yet — try again next cycle
        del _pending_goals[match_id]
        _send_goal_push(data, recipients, week, row, pending, scorers or [])
        # Always ask for a save after a send: broadcast_push() wrote a push_log entry into
        # `data` (and maybe pruned a dead subscription). Returning True only on a pruned
        # subscription, as this used to, meant almost every goal push vanished from the Admin
        # push log, since the poller only saves when a check reports a change.
        changed = True
    return changed

def _active_draw_numbers(product):
    """Draw numbers for this product's not-yet-fully-settled weeks — kept fresh independently of
    whatever the 'current' open-for-betting draw is. Root cause of the Wednesday-coupon-frozen
    bug: once a newer draw opened, this product's single cache slot got overwritten with it, so
    the older week's match_ids no longer matched anything in drawData and its rows just stopped
    updating (isFinished() never saw fresh data, so settled_result froze permanently)."""
    try:
        weeks = load_data().get('weeks', [])
    except Exception as e:
        print(f'_active_draw_numbers error ({product}): {e}')
        return set()
    numbers = set()
    for w in weeks:
        if w.get('product', 'stryktipset') != product:
            continue
        dn = w.get('draw_number')
        rows = w.get('rows') or []
        if dn and any(not r.get('settled_result') for r in rows):
            numbers.add(dn)
    return numbers

RESULT_POLL_WINDOW_DAYS = 21
# A week falls out of _active_draw_numbers() the moment every row has a *score-derived*
# settled_result — which happens right at full-time, well before Svenska Spel actually finalizes
# the official result/payout (that can lag kickoff by hours, sometimes into the next day — see
# fetch_result()). Once a week drops out of "active", background_poller() stops calling
# fetch_result() for its draw_number entirely — so if the payout genuinely wasn't published yet at
# that exact moment, it would simply never get fetched again, ever, even once Svenska Spel does
# publish it. Real symptom: a 12-rätt week's payout missing from Historik days later. This
# separately tracks draw_numbers whose payout we still don't have cached, for any week recent
# enough that one might plausibly still be coming (bounded, not forever, so a draw Svenska Spel
# never finalizes — e.g. a cancelled/void round — doesn't get polled indefinitely years later).
def _draw_numbers_awaiting_result(product):
    try:
        weeks = load_data().get('weeks', [])
    except Exception as e:
        print(f'_draw_numbers_awaiting_result error ({product}): {e}')
        return set()
    cutoff = datetime.now(timezone.utc) - timedelta(days=RESULT_POLL_WINDOW_DAYS)
    numbers = set()
    for w in weeks:
        if w.get('product', 'stryktipset') != product:
            continue
        dn = w.get('draw_number')
        if not dn or dn in _result_cache[product]:
            continue
        created = w.get('created_at')
        try:
            created_dt = datetime.fromisoformat(created) if created else None
        except Exception:
            created_dt = None
        if created_dt and created_dt < cutoff:
            continue
        numbers.add(dn)
    return numbers

# Diagnostic-only heartbeat, not persisted (in-memory, resets on restart) — added after a real
# incident where every poller-driven push (first-match-started, goal notifications) silently
# never fired despite live delivery being separately confirmed working, and there was no way to
# tell from the app itself whether the poller thread was even still cycling at all, short of
# Railway log access that wasn't reachable at the time. Same reasoning as the push-broadcast
# `delivery` breakdown: make an otherwise-invisible failure mode checkable from the Admin tab.
_poller_heartbeat = {'last_cycle_at': None, 'cycle_count': 0, 'last_error': None}

def background_poller():
    time.sleep(5)
    # One-time catch-up at process start: any already-fully-settled week, regardless of age,
    # whose official result/payout was never fetched (e.g. because it settled before the
    # time-bounded polling in _draw_numbers_awaiting_result() even existed) gets one fetch
    # attempt now — deliberately unbounded by RESULT_POLL_WINDOW_DAYS, since this only ever runs
    # once per process start, not every cycle, so it can't become an ever-growing indefinite poll.
    try:
        for w in load_data().get('weeks', []):
            if w.get('official_result'):
                continue
            rows = w.get('rows') or []
            if rows and all(r.get('settled_result') for r in rows):
                fetch_result(w.get('product', 'stryktipset'), w.get('draw_number'))
    except Exception as e:
        print(f'Background poller startup result backfill error: {e}')
    while True:
        try:
            any_live = False
            for product in PRODUCTS:
                try:
                    draw = fetch_draw(product)
                    if has_live_match(draw):
                        any_live = True
                    draw_numbers = _active_draw_numbers(product)
                    current_dn = (draw or {}).get('draw_number')
                    if current_dn:
                        draw_numbers.add(current_dn)
                    for dn in draw_numbers:
                        d = draw if dn == current_dn else fetch_draw(product, draw_number=dn)
                        if has_live_match(d):
                            any_live = True
                        if dn not in _result_cache[product]:
                            fetch_result(product, dn)
                    # Weeks whose rows are all score-settled (so no longer in draw_numbers above,
                    # no need to refresh their draw data) but whose official payout hasn't shown
                    # up yet still need polling for that specifically — see
                    # _draw_numbers_awaiting_result()'s own comment for why this is separate.
                    for dn in _draw_numbers_awaiting_result(product) - draw_numbers:
                        fetch_result(product, dn)
                except Exception as e:
                    print(f'Background poller error ({product}): {e}')
            try:
                data = load_data()
                notif_changed = check_first_match_notifications(data)
                if check_settlement_notifications(data):
                    notif_changed = True
                if check_upload_reminder_notifications(data):
                    notif_changed = True
                if check_matchday_reminder_notifications(data):
                    notif_changed = True
                if check_goal_notifications(data):
                    notif_changed = True
                if notif_changed:
                    save_data(data)
            except Exception as e:
                print(f'Background poller notification check error: {e}')
            try:
                persist_finished_match_events(data)
            except Exception as e:
                print(f'Background poller match-events error: {e}')
            _poller_heartbeat['last_cycle_at'] = datetime.now(timezone.utc).isoformat()
            _poller_heartbeat['cycle_count'] += 1
            _poller_heartbeat['last_error'] = None
        except Exception as e:
            # Belt-and-suspenders: the two try/excepts above already cover everything expected to
            # actually fail, but an uncaught exception anywhere in this loop would otherwise kill
            # this thread permanently and silently — the rest of the app (logins, uploads, manual
            # refresh) would keep working fine with nothing to indicate the poller had died. This
            # outer catch means the loop always survives to the next sleep/cycle no matter what.
            print(f'Background poller top-level error (thread would have died without this): {e}')
            _poller_heartbeat['last_error'] = str(e)
        # A queued goal push (waiting for ESPN's scorer) needs the fast cadence even if the
        # match just ended — otherwise a last-minute goal could wait out the 10-min idle sleep.
        time.sleep(LIVE_POLL_SECONDS if any_live or _pending_goals else IDLE_POLL_SECONDS)

threading.Thread(target=background_poller, daemon=True).start()


# ── COUPON DECODE (Gemini vision) ──
# Switched from Claude to Gemini after manual side-by-side testing showed Gemini reading the
# pill grid correctly on the first try — the exact thing 10 rounds of Claude prompt/pipeline
# engineering couldn't reliably fix (see CLAUDE.md decode-flow history v1-v10). Different vision
# encoders clearly have different strengths on this specific fine-grained-grid task.

_gemini_client = None

def get_gemini():
    global _gemini_client
    if _gemini_client is None:
        key = os.environ.get('GEMINI_API_KEY')
        if not key:
            return None
        from google import genai
        _gemini_client = genai.Client(api_key=key)
    return _gemini_client

PRODUCT_LABELS = {'stryktipset': 'Stryktipset', 'europatipset': 'Europatipset'}

def build_describe_prompt(expected_rows):
    # Which product (Stryktipset vs Europatipset) this is gets auto-detected afterward by
    # matching decoded team names against both products' live draws — not known yet here, and
    # not needed: the product name was only ever cosmetic framing text, irrelevant to reading
    # the pill grid itself.
    return (
        f"This is a screenshot of a Svenska Spel Stryktipset- or Europatipset-style football pool betting "
        f"coupon. It has a numbered list of matches (usually {expected_rows}), each with three small pill-shaped buttons in "
        "a fixed left-to-right order: '1', 'X', '2'. A pill is SELECTED if its background is a solid dark navy "
        "blue with white text, and NOT selected if its background is white/very light with a thin gray border "
        "and dark text.\n\n"
        "Some rows ALSO have a small separate square badge with just the letter 'M' in it (dark outline, white "
        "or light fill), positioned between the kickoff time/live score and the three pills — clearly separate "
        "from the '1'/'X'/'2' pills themselves, and only present on some rows, not all. Check for this badge on "
        "every row independently; do not assume it repeats or skips in any pattern.\n\n"
        "Process the rows ONE AT A TIME, in strict order from the first row to the last. Do NOT skip ahead and do "
        "NOT batch multiple rows together — for EVERY row, immediately after analyzing it, output its result line "
        "before moving to the next row.\n\n"
        "Before row 1, output one line: SYSTEM_TYPE: <the label near the top of the coupon, e.g. 'M-system', "
        "'B-system', 'Helsystem', or 'Enkelrad' if none is visible>\n\n"
        "Then for every single row, output exactly this two-part block, in order:\n"
        "Analysis: name the two teams, then describe what you see for the '1', 'X', '2' pills individually — do "
        "not assume a pattern from previous rows, and do not stop looking after finding the first selected pill. "
        "It is common and expected for two pills to be selected on the same row at once (e.g. X and 2 both "
        "selected, 1 empty) — this is a normal 'garderad rad' (system bet row), not an error. Then also state "
        "whether the small 'M' badge is present on this row.\n"
        "ROW <n> | <home team> - <away team> | <kickoff text> | 1=<0 or 1> X=<0 or 1> 2=<0 or 1> M=<0 or 1>\n\n"
        "Use 1 for selected/present, 0 for not, in the ROW line. Example of two complete row blocks:\n"
        "Analysis: The 1 pill is white with a gray border — not selected. The X pill is solid dark navy with "
        "white text — selected. The 2 pill is also solid dark navy with white text — selected. No 'M' badge is "
        "visible on this row.\n"
        "ROW 7 | Cardiff - Sheffield U | Idag 16:00 | 1=0 X=1 2=1 M=0\n\n"
        "Analysis: The 1 pill is solid dark navy with white text — selected. The X and 2 pills are white with a "
        "gray border — not selected. A small square 'M' badge is visible between the kickoff time and the pills.\n"
        "ROW 11 | Sheffield U - Norwich | 17:00 | 1=1 X=0 2=0 M=1\n\n"
        f"Begin now with SYSTEM_TYPE, then Row 1's analysis and ROW line, then Row 2's, continuing strictly in "
        f"order through every row visible on the coupon (expect {expected_rows} rows total). Do not skip any row."
    )

ROW_LINE_RE = re.compile(
    r'ROW\s+(\d+)\s*\|\s*(.+?)\s*-\s*(.+?)\s*\|\s*(.*?)\s*\|\s*1=([01])\s+X=([01])\s+2=([01])(?:\s+M=([01]))?',
    re.IGNORECASE,
)
SYSTEM_TYPE_RE = re.compile(r'SYSTEM_TYPE:\s*(.+)', re.IGNORECASE)

def parse_decode_analysis(text):
    """Deterministically parse every 'ROW <n> | ...' result line out of the model's response
    (interleaved one per row, right after that row's own analysis) — no second LLM call
    involved, so nothing can get lost in an LLM 're-transcribing itself' step."""
    rows = []
    for m in ROW_LINE_RE.finditer(text):
        row_num, home, away, kickoff, one, x, two, marked = m.groups()
        picks = []
        if one == '1': picks.append('1')
        if x == '1': picks.append('X')
        if two == '1': picks.append('2')
        rows.append({
            'row_num': int(row_num),
            'home': home.strip(),
            'away': away.strip(),
            'kickoff_time': kickoff.strip(),
            'picks': picks or ['1'],
            'zero_picks_read': not picks,
            'marked': marked == '1',
        })
    sys_match = SYSTEM_TYPE_RE.search(text)
    system_type = sys_match.group(1).strip() if sys_match else 'Enkelrad'
    return system_type, rows

def fuzzy_match_event(home, away, events):
    query = f'{home} {away}'.lower().strip()
    best, best_score = None, 0.0
    for ev in events:
        candidate = f"{ev['home']} {ev['away']}".lower().strip()
        score = SequenceMatcher(None, query, candidate).ratio()
        if score > best_score:
            best, best_score = ev, score
    return best, best_score

# Model fallback chain + a hard overall time budget for decode. History (see "Coupon decode
# flow" in CLAUDE.md for the full story):
#  - The original fallbacks (gemini-flash-latest, gemini-2.5-flash) were never verified and
#    turned out to 404 for this key ("no longer available to new users") — so the "fallback"
#    never actually fell back to anything, and every Gemini free-tier overload of the primary
#    surfaced as a hard decode failure.
#  - Retrying the *same* overloaded model with 2s/5s backoff mostly just burned time: Railway
#    logs on 2026-11-28 showed 429 RESOURCE_EXHAUSTED (daily free-tier quota — retrying in a few
#    seconds can never help) and 503/504 (demand spike) on gemini-3.5-flash, while other model IDs
#    answered fine at the very same moment. Moving on to the next model is the better bet.
# Every ID below was verified on 2026-11-28 against the live API with the production key, and
# benchmarked on a real stored coupon photo with hand-corrected picks as ground truth:
#   gemini-3.5-flash        — the long-standing primary (v11 decode testing); 429 that day
#   gemini-3-flash-preview  — 13/13 rows correct, ~9s
#   gemini-3.8-flash        — 503 overloaded that day; newest Flash, not yet benchmarked
#   gemini-3.5-flash-lite   — 8/13 correct, ~3s: worse at the pill grid, so last resort only
#                             (the editable preview catches its misreads; better than an error)
# Re-run that benchmark before reordering this list — "the model exists" is not the same as
# "the model reads the pill grid correctly".
DECODE_MODEL_FALLBACKS = ('gemini-3.5-flash', 'gemini-3-flash-preview', 'gemini-3.8-flash', 'gemini-3.5-flash-lite')

# Hard ceiling for the whole decode call, across every model/attempt — so the user always gets
# either a result or the "✏️ Fyll i manuellt istället" fallback within about a minute, instead
# of the old worst case (3 models x 3 attempts x 45s timeout + backoff, ~7 min) that looked like
# a hang. Each attempt's own HTTP timeout is capped at DECODE_ATTEMPT_TIMEOUT_S and also at
# whatever's left of the budget; a healthy decode takes ~3-10s.
DECODE_TOTAL_BUDGET_S = 60
DECODE_ATTEMPT_TIMEOUT_S = 25
DECODE_MIN_ATTEMPT_S = 5  # don't start an attempt with less budget than this left
DECODE_RETRYABLE_CODES = (429, 500, 503, 504)
# Models whose read of the pill grid is known to be noticeably worse (benchmark above) — the
# decode preview shows a stronger "expect errors" warning when one of these answered.
DECODE_WEAK_MODELS = ('gemini-3.5-flash-lite',)

def _gemini_error_detail(e):
    """Gemini's own human-readable error text (e.g. "no longer available to new users", "quota
    exceeded", or a region restriction) — logging only the numeric code hid exactly the part that
    explains *why* a model failed (a 404 on gemini-3-flash-preview from the US-hosted server, while
    it worked fine from Sweden, was undiagnosable from the code alone)."""
    msg = getattr(e, 'message', None) or str(e)
    return ' '.join(str(msg).split())[:400]

class DecodeModelsFailed(Exception):
    """Every model failed with a retryable error (or the time budget ran out)."""

class DecodeNonRetryable(Exception):
    """A model failed in a way retrying/falling back won't fix (bad key, malformed request)."""

def _generate_content_with_retry(client, log_prefix='decode_coupon', **kwargs):
    """One attempt per model, in DECODE_MODEL_FALLBACKS order, moving on immediately on any
    retryable failure (or a 404 = model not available to this key). If every model failed and
    there's still budget left, does one more pass after a short pause — a demand spike often
    clears within seconds. Non-retryable errors (bad key, malformed request) raise
    DecodeNonRetryable immediately; exhausting every model raises DecodeModelsFailed.
    Returns (response, model_id) so the caller can tell the user when a fallback answered."""
    from google.genai import errors as genai_errors
    from google.genai import types as genai_types
    deadline = time.monotonic() + DECODE_TOTAL_BUDGET_S
    last_error = None
    for pass_num in (1, 2):
        if pass_num == 2:
            if deadline - time.monotonic() < DECODE_MIN_ATTEMPT_S + 2:
                break
            print(f'{log_prefix}: every model failed — one more pass in 2s')
            time.sleep(2)
        for model in DECODE_MODEL_FALLBACKS:
            remaining = deadline - time.monotonic()
            if remaining < DECODE_MIN_ATTEMPT_S:
                print(f'{log_prefix}: time budget ({DECODE_TOTAL_BUDGET_S}s) used up — giving up')
                raise DecodeModelsFailed(f'time budget used up; last error: {last_error}')
            timeout_ms = int(min(DECODE_ATTEMPT_TIMEOUT_S, remaining) * 1000)
            config = genai_types.GenerateContentConfig(http_options=genai_types.HttpOptions(timeout=timeout_ms))
            try:
                resp = client.models.generate_content(model=model, config=config, **kwargs)
                print(f'{log_prefix}: answered by {model} (pass {pass_num})')
                return resp, model
            except genai_errors.APIError as e:
                last_error = e
                detail = _gemini_error_detail(e)
                if e.code == 404 or e.code in DECODE_RETRYABLE_CODES:
                    print(f'{log_prefix}: {model} failed with {e.code} {e.status} — {detail} — trying next model')
                    continue
                print(f'{log_prefix}: {model} failed with non-retryable {e.code} {e.status} — {detail}')
                raise DecodeNonRetryable(f'{model}: {e.code} {e.status} — {detail}') from e
            except Exception as e:
                # Not a structured API error — most likely the per-attempt timeout firing, or
                # some other transport failure. Treated as retryable: move on to the next model.
                last_error = e
                print(f'{log_prefix}: {model} failed with {type(e).__name__}: {_gemini_error_detail(e)} — trying next model')
    raise DecodeModelsFailed(f'every model failed; last error: {last_error}')

# Every decode failure returns a short, stable error_code plus a per-request `ref` — shown in the
# app as e.g. "Felkod: AI-BUSY · ref 3fa9c1" so the group can just send that to David, who can
# then find the exact request in `railway logs` (every log line for a decode is prefixed with
# its ref). Codes:
#   NO-KEY    GEMINI_API_KEY missing on the server          (config — David's to fix)
#   NO-IMG    request had no image                          (client bug)
#   IMG-READ  Pillow couldn't open the file                 (odd format — try a screenshot)
#   AI-BUSY   every Gemini model was overloaded/out of quota/timed out within the time budget
#   AI-ERR    Gemini refused in a non-retryable way         (bad key, malformed request, ...)
#   AI-EMPTY  a model answered with no text
#   AI-PARSE  the answer had no parsable ROW lines
#   AI-ROWS   parsed row count didn't match the draw's      (usually a cropped photo)
# The frontend adds its own NET (decode request itself failed / non-JSON answer) and SAVE /
# SAVE-NET codes for the save step.
def _decode_error(ref, code, message, status=500, detail=None):
    print(f'decode_coupon [{ref}]: ERROR {code} — {detail or message}')
    return jsonify({'status': 'error', 'error_code': code, 'ref': ref, 'message': message}), status

@app.route('/api/coupon/decode', methods=['POST'])
def decode_coupon():
    ref = secrets.token_hex(3)
    log_prefix = f'decode_coupon [{ref}]'
    # Login required: each decode spends Gemini quota, and uploading already needs a login in the UI.
    uploader_user, _ = _require_login()
    if not uploader_user:
        return _auth_error()
    client = get_gemini()
    if client is None:
        return _decode_error(ref, 'NO-KEY', 'Servern saknar AI-nyckel.')
    if 'image' not in request.files:
        return _decode_error(ref, 'NO-IMG', 'Ingen bild skickades.', 400)

    img = request.files['image']
    img_bytes = img.read()
    media_type = img.mimetype or 'image/jpeg'
    print(f'{log_prefix}: start — user={uploader_user["username"]}, {len(img_bytes)} bytes, {media_type}')

    try:
        pil_img = Image.open(io.BytesIO(img_bytes))
        pil_img.load()
    except Exception as e:
        return _decode_error(ref, 'IMG-READ', 'Kunde inte läsa bildformatet — prova en vanlig skärmdump.', 400, detail=str(e))

    # Product isn't known yet — fetch both live draws up front so we can auto-detect
    # afterward by matching decoded team names against each one's fixtures.
    draws = {p: current_draw(p) for p in PRODUCTS}
    row_counts = {len((draws[p] or {}).get('events', [])) for p in PRODUCTS if draws[p]}
    row_counts.discard(0)
    valid_row_counts = row_counts or {13}
    expected_rows = max(valid_row_counts)

    try:
        # Single call: the model reasons in plain text first, then ends with a strict
        # machine-readable summary block that we parse with a regex — no second LLM call
        # "transcribing" its own analysis. This is the AI's best-effort first draft; the
        # frontend always shows it as an editable preview (with the original photo visible
        # alongside it) rather than expecting a perfect unassisted read.
        from google.genai import types as genai_types
        resp, used_model = _generate_content_with_retry(
            client,
            log_prefix=log_prefix,
            contents=[
                build_describe_prompt(expected_rows),
                genai_types.Part.from_bytes(data=img_bytes, mime_type=media_type),
            ],
        )
        analysis_text = resp.text or ''
        if not analysis_text.strip():
            return _decode_error(ref, 'AI-EMPTY', 'AI:n gav inget svar — försök igen.', detail=f'{used_model} returned empty text')
        print(f'--- {log_prefix} raw analysis ({used_model}) ---')
        print(analysis_text)
        print(f'--- {log_prefix} end raw analysis ---')
        system_type, rows = parse_decode_analysis(analysis_text)
        if not rows:
            return _decode_error(ref, 'AI-PARSE', 'Kunde inte tolka AI:ns svar — försök igen.', detail=f'{used_model}: no ROW lines parsed')
        if len(rows) not in valid_row_counts:
            expected_str = '/'.join(str(n) for n in sorted(valid_row_counts))
            return _decode_error(ref, 'AI-ROWS', f'Läste {len(rows)} rader, förväntade {expected_str} — kolla att hela kupongen syns på bilden och försök igen.',
                                 detail=f'{used_model}: parsed {len(rows)} rows, expected {expected_str}')
    except DecodeModelsFailed as e:
        return _decode_error(ref, 'AI-BUSY', 'AI-tolkningen är överbelastad just nu. Försök igen om en stund, eller fyll i manuellt.', detail=str(e))
    except DecodeNonRetryable as e:
        return _decode_error(ref, 'AI-ERR', 'AI-tolkningen misslyckades.', detail=str(e))
    except Exception as e:
        return _decode_error(ref, 'AI-ERR', 'AI-tolkningen misslyckades.', detail=f'{type(e).__name__}: {e}')

    # Auto-detect which product this is: fuzzy-match the decoded team names against each
    # product's live draw and pick whichever one actually explains the coupon.
    best_product, best_score, best_matches = None, -1.0, None
    for p in PRODUCTS:
        events = (draws[p] or {}).get('events', [])
        if not events:
            continue
        matches = [fuzzy_match_event(r.get('home', ''), r.get('away', ''), events) for r in rows]
        score = sum(s for _, s in matches)
        print(f'product detection: {p} scored {score:.2f} across {len(rows)} rows')
        if score > best_score:
            best_product, best_score, best_matches = p, score, matches

    if best_product is None:
        best_product, best_matches = 'stryktipset', [(None, 0.0)] * len(rows)

    for row, (match, score) in zip(rows, best_matches):
        if match and score > 0.55:
            row['match_id'] = match['match_id']
            row['match_start'] = match['match_start']
            row['low_confidence'] = row['zero_picks_read']
        else:
            row['match_id'] = None
            row['match_start'] = None
            row['low_confidence'] = True

    draw = draws[best_product]
    print(f'{log_prefix}: ok — {used_model}, {best_product}, {len(rows)} rows')
    return jsonify({
        'status': 'ok',
        'system_type': system_type,
        'rows': rows,
        'draw_number': (draw or {}).get('draw_number'),
        'product': best_product,
        # Which model actually read the coupon — the preview warns to double-check every row when
        # it wasn't the primary (and more strongly for a known-weak one), see decodePreviewHtml().
        'model': used_model,
        'fallback': used_model != DECODE_MODEL_FALLBACKS[0],
        'weak_model': used_model in DECODE_WEAK_MODELS,
        'ref': ref,
    })

@app.route('/api/coupon/save', methods=['POST'])
def save_coupon():
    payload = request.json or {}
    requester, data = _require_login()
    if not requester:
        return _auth_error()
    # Only an admin may credit the coupon to someone else (the upload-on-behalf dropdown);
    # everyone else's uploads are always attributed to themselves, whatever the payload says.
    if not requester.get('is_admin'):
        payload['uploaded_by'] = requester.get('display_name') or requester.get('username')
        payload['uploaded_by_username'] = requester.get('username')
    weeks = data.setdefault('weeks', [])

    product = payload.get('product', 'stryktipset')
    if product not in PRODUCTS:
        product = 'stryktipset'
    week_id = payload.get('id') or f"week-{product}-{payload.get('draw_number', 'x')}-{int(time.time())}"

    idx = next((i for i, w in enumerate(weeks) if w.get('id') == week_id), None)
    has_image = weeks[idx].get('has_image', False) if idx is not None else False
    image_b64 = payload.get('image_base64')
    if image_b64:
        try:
            store_coupon_image(week_id, base64.b64decode(image_b64))
            has_image = True
        except Exception as e:
            print(f'save_coupon: failed to store image ({e})')

    week = {
        'id': week_id,
        'product': product,
        'draw_number': payload.get('draw_number'),
        'uploaded_by': payload.get('uploaded_by'),
        'system_type': payload.get('system_type', 'Enkelrad'),
        'rows': payload.get('rows', []),
        'has_image': has_image,
        'created_at': datetime.now(timezone.utc).isoformat(),
    }
    uploader = find_user(data, payload.get('uploaded_by_username')) if payload.get('uploaded_by_username') else None
    if uploader:
        week['uploaded_by_username'] = uploader.get('username')
    if idx is not None:
        for field in MANUAL_MONEY_FIELDS:  # a re-upload of the same draw keeps the entered payout
            if field in weeks[idx]:
                week[field] = weeks[idx][field]

    is_new_week = idx is None
    if idx is not None:
        weeks[idx] = week
    else:
        weeks.append(week)

    # Only a genuinely new week fires the "new coupon" push — a re-upload correcting an existing
    # one (see "Kupong shows all active coupons" in CLAUDE.md) shouldn't spam the group again.
    # Goes to literally everyone now, including the uploader themselves (asked for directly) —
    # previously excluded via exclude_username, on the reasoning that you already know you just
    # uploaded it; in practice that exclusion made this push impossible to verify from the
    # uploader's own device, which is exactly the device someone checks first.
    if is_new_week:
        broadcast_push(
            data,
            title='Ny kupong uppladdad',
            body=f'{payload.get("uploaded_by") or "Någon"} laddade upp {PRODUCT_LABELS.get(product, product)} {week_date_label(week.get("rows"), week.get("draw_number"))}',
            tag=f'new-coupon-{week_id}',
        )

    save_data(data)
    return jsonify({'status': 'ok', 'week': week})

# Hand-entered money per coupon (asked for directly). Payout: the group plays reduced systems, so
# the official payout for "N rätt" isn't what they actually won. Stake: the app never stored what a
# coupon cost; the frontend works it out for full systems (1 kr per row), but a reduced system's
# row count can't be derived from the picks, so it's entered by hand. The uploader of that coupon
# and an admin can enter either; it lives on the week, and /api/save never lets a client
# overwrite it. A re-upload of the same draw keeps both.
MONEY_KINDS = {'payout': 'vinsten', 'stake': 'insatsen'}
MANUAL_MONEY_FIELDS = tuple(f'manual_{k}{suffix}' for k in MONEY_KINDS for suffix in ('', '_by', '_at'))

def _is_week_uploader(user, week):
    if week.get('uploaded_by_username'):
        return week['uploaded_by_username'].lower() == (user.get('username') or '').lower()
    # Older weeks only have the display name.
    name = (week.get('uploaded_by') or '').strip().lower()
    return bool(name) and name in ((user.get('display_name') or '').strip().lower(), (user.get('username') or '').lower())

@app.route('/api/coupon/payout', methods=['POST'])
def set_coupon_payout():
    """{id, amount, kind: 'payout' (default) | 'stake'}; amount null/'' clears it."""
    payload = request.json or {}
    requester, data = _require_login()
    if not requester:
        return _auth_error()
    kind = payload.get('kind') or 'payout'
    if kind not in MONEY_KINDS:
        return jsonify({'status': 'error', 'message': 'Okänd typ'}), 400
    week = next((w for w in data.get('weeks', []) if w.get('id') == payload.get('id')), None)
    if not week:
        return jsonify({'status': 'error', 'message': 'Kupongen finns inte längre'}), 404
    if not (requester.get('is_admin') or _is_week_uploader(requester, week)):
        g.auth_status = 403
        return _auth_error()
    amount = payload.get('amount')
    field = f'manual_{kind}'
    if amount is None or amount == '':
        for suffix in ('', '_by', '_at'):
            week.pop(field + suffix, None)
    else:
        try:
            amount = round(float(str(amount).replace(' ', '').replace('\u00a0', '').replace(',', '.')), 2)
        except ValueError:
            return jsonify({'status': 'error', 'message': f'Ange {MONEY_KINDS[kind]} som ett belopp i kronor'}), 400
        if amount < 0 or amount > 100_000_000:
            return jsonify({'status': 'error', 'message': 'Orimligt belopp'}), 400
        week[field] = amount
        week[field + '_by'] = requester.get('display_name') or requester.get('username')
        week[field + '_at'] = datetime.now(timezone.utc).isoformat()
    save_data(data)
    return jsonify({'status': 'ok', 'week': week})

@app.route('/api/push/vapid-public-key')
def vapid_public_key():
    return jsonify({'key': VAPID_PUBLIC_KEY})

@app.route('/api/push/test', methods=['POST'])
def push_test():
    """Manual one-off test send — same broadcast_push() path as real notifications, but only ever
    to the logged-in user themselves. Used to confirm actual delivery end-to-end after the
    service-worker-scope bug fix (see CLAUDE.md)."""
    payload = request.json or {}
    title = payload.get('title') or 'Testnotis'
    body = payload.get('body') or 'Om du ser detta funkar push-notiser! 🎉'
    user, data = _require_login()
    if not user:
        return _auth_error()
    if broadcast_push({'users': [user]}, title=title, body=body, tag='test-push', log_data=data):
        for u in data.get('users', []):
            if u.get('username') == user.get('username'):
                u['push_subscriptions'] = user.get('push_subscriptions')
    save_data(data)  # always, not just on a dropped subscription — the push-log entry needs saving too
    return jsonify({'status': 'ok'})

# ── AUTH ──
# Signed bearer tokens. Before this, every endpoint trusted a `username` the client simply sent
# along — so anyone who had the app's URL (no password, no login) could read the horse coupons as
# "tommy", use every admin tool as "david" (including resetting passwords), or overwrite the whole
# database through /api/save. Now /api/login (and /api/change-password) hand out a token signed
# with a server-side secret; every endpoint that writes or is restricted takes the user from that
# token and ignores whatever username the request claims.
# The token carries a fingerprint of the user's password hash, so changing or resetting a
# password invalidates every token issued before it — a reset really does lock the old session out.
AUTH_TOKEN_MAX_AGE = 60 * 60 * 24 * 60  # 60 days; the client drops its session after 30 anyway
AUTH_SECRET_FILE = os.path.join(os.path.dirname(__file__), 'auth_secret.txt')
_auth_serializer = None

def _auth_secret():
    """AUTH_SECRET env var if set; otherwise generated once and stored in Mongo (stryk_meta), so
    it survives redeploys without anyone having to create or paste a secret anywhere. Returns
    (secret, durable) — durable=False for the local-file fallback, which isn't cached so a
    Mongo connection that comes back later still wins."""
    env = os.environ.get('AUTH_SECRET')
    if env:
        return env, True
    db = get_db()
    if db is not None:
        doc = db.stryk_meta.find_one({'_id': 'auth_secret'})
        if doc:
            return doc['value'], True
        value = secrets.token_hex(32)
        try:
            db.stryk_meta.insert_one({'_id': 'auth_secret', 'value': value})
        except Exception:
            # Another request created it first — use whichever one got stored.
            doc = db.stryk_meta.find_one({'_id': 'auth_secret'})
            if doc:
                return doc['value'], True
            return value, False  # couldn't store it — don't cache a secret that won't survive
        return value, True
    if os.path.exists(AUTH_SECRET_FILE):
        with open(AUTH_SECRET_FILE, 'r', encoding='utf-8') as f:
            return f.read().strip(), False
    value = secrets.token_hex(32)
    with open(AUTH_SECRET_FILE, 'w', encoding='utf-8') as f:
        f.write(value)
    return value, False

def _serializer():
    global _auth_serializer
    if _auth_serializer is not None:
        return _auth_serializer
    from itsdangerous import URLSafeTimedSerializer
    secret, durable = _auth_secret()
    serializer = URLSafeTimedSerializer(secret, salt='stryk-auth')
    if durable:
        _auth_serializer = serializer
    return serializer

def _password_fingerprint(user):
    return hashlib.sha256((user.get('password_hash') or '').encode('utf-8')).hexdigest()[:16]

def issue_token(user):
    return _serializer().dumps({'u': user['username'], 'pf': _password_fingerprint(user)})

def _authed_user(data):
    """The user this request's `Authorization: Bearer <token>` belongs to, or None. Also None
    while the account still has must_change_password — the seed password alone never gets a
    working session."""
    from itsdangerous import BadSignature
    header = request.headers.get('Authorization', '')
    if not header.startswith('Bearer '):
        return None
    try:
        payload = _serializer().loads(header[7:].strip(), max_age=AUTH_TOKEN_MAX_AGE)
    except BadSignature:  # also covers SignatureExpired
        return None
    user = find_user(data, payload.get('u'))
    if not user or payload.get('pf') != _password_fingerprint(user) or user.get('must_change_password'):
        return None
    return user

def _require_login():
    """(user, data). user is None without a valid token — and g.auth_status says why, for
    _auth_error()."""
    data = load_data()
    user = _authed_user(data)
    g.auth_status = 401 if user is None else None
    return user, data

def _require_admin():
    user, data = _require_login()
    if user is not None and not user.get('is_admin'):
        g.auth_status = 403
        return None, data
    return user, data

def _auth_error():
    """401 = no/invalid/expired token — the client clears its session and asks for a login.
    403 = a valid login that just isn't allowed to do this."""
    if getattr(g, 'auth_status', 401) == 403:
        return jsonify({'status': 'error', 'error_code': 'FORBIDDEN', 'message': 'Du har inte behörighet till det här.'}), 403
    return jsonify({'status': 'error', 'error_code': 'AUTH', 'message': 'Du behöver logga in igen.'}), 401

@app.route('/api/admin/overview')
def admin_overview():
    requester, data = _require_admin()
    if not requester:
        return _auth_error()
    users = [{
        'username': u.get('username'),
        'display_name': u.get('display_name'),
        'last_login': u.get('last_login'),
        'last_active': u.get('last_active'),
        'push_enabled': bool(u.get('push_subscriptions')),
        'push_subscription_count': len(u.get('push_subscriptions') or []),
        'goal_notifications_enabled': bool(u.get('goal_notifications_enabled')),
    } for u in data.get('users', [])]
    push_log = list(reversed(data.get('push_log') or []))
    return jsonify({
        'status': 'ok', 'users': users, 'poller': _poller_heartbeat, 'push_log': push_log,
        'next_scheduled_pushes': next_scheduled_pushes(data),
    })

@app.route('/api/activity-ping', methods=['POST'])
def activity_ping():
    """Stamps user.last_active (UTC ISO) — unlike last_login, which only updates on an actual
    login, this fires every time the app is opened or comes back to the foreground (see
    pingActivity() in templates/index.html), so the Admin tab can show real recent usage rather
    than just whoever last typed their password. The user comes from the session token."""
    user, data = _require_login()
    if not user:
        return _auth_error()
    user['last_active'] = datetime.now(timezone.utc).isoformat()
    save_data(data)
    return jsonify({'status': 'ok'})

@app.route('/api/admin/goal-notifications', methods=['POST'])
def admin_goal_notifications():
    """Per-user toggle, not a bulk targets list like push-broadcast — this is managing one
    person's standing preference, not composing a one-off message to a chosen audience, so a
    simple one-username-at-a-time call maps directly onto a checkbox list in the admin UI."""
    payload = request.json or {}
    requester, data = _require_admin()
    if not requester:
        return _auth_error()
    target = find_user(data, payload.get('target_username'))
    if not target:
        return jsonify({'status': 'error', 'message': 'Unknown user'}), 404
    target['goal_notifications_enabled'] = bool(payload.get('enabled'))
    save_data(data)
    return jsonify({'status': 'ok'})

@app.route('/api/admin/set-uploader-turn', methods=['POST'])
def admin_set_uploader_turn():
    """Manual correction for uploader_rotation_index — needed because advanceUploaderRotation()
    just blindly moves the pointer forward by one on every successful save with no idea whether
    that save was a genuine new upload or an accidental duplicate (e.g. a double-tapped Spara-
    kupong button before it had a disabled/loading state — see CLAUDE.md). No way to fix a
    pointer that's drifted without this."""
    payload = request.json or {}
    requester, data = _require_admin()
    if not requester:
        return _auth_error()
    rotation = data.get('uploader_rotation') or []
    target_username = (payload.get('target_username') or '').strip().lower()
    try:
        new_index = rotation.index(target_username)
    except ValueError:
        return jsonify({'status': 'error', 'message': 'Okänt användarnamn i rotationen'}), 400
    data['uploader_rotation_index'] = new_index
    save_data(data)
    return jsonify({'status': 'ok'})

@app.route('/api/admin/swap-uploader-turn', methods=['POST'])
def admin_swap_uploader_turn():
    """Swaps two people's fixed positions in uploader_rotation (the pointer/index is untouched) —
    for a one-off 'we're trading turns this round' request (asked for directly: David and Victor
    swapping for a single round, then back to normal). Unlike set-uploader-turn above, which just
    moves the pointer to whoever's turn it should be *right now*, a plain pointer move would skip
    or double someone's turn here: advanceUploaderRotation() always walks the array in fixed
    order, so if David's slot (say index 2) is skipped past onto Victor's (index 3) without the
    array itself changing, the person normally after Victor comes up too early and everyone after
    them in the list drifts permanently — not just for this round. Swapping the two array slots
    instead means whoever's turn is active right now simply becomes the other person, and the
    walk continues exactly as before through everyone else once both have gone. Calling this same
    endpoint with the same two usernames a second time (e.g. after the swapped-in person's round
    is done) swaps them right back, since a swap is its own inverse — no separate 'undo' endpoint
    needed."""
    payload = request.json or {}
    requester, data = _require_admin()
    if not requester:
        return _auth_error()
    rotation = data.get('uploader_rotation') or []
    user_a = (payload.get('user_a') or '').strip().lower()
    user_b = (payload.get('user_b') or '').strip().lower()
    if user_a == user_b:
        return jsonify({'status': 'error', 'message': 'Välj två olika personer'}), 400
    try:
        idx_a = rotation.index(user_a)
        idx_b = rotation.index(user_b)
    except ValueError:
        return jsonify({'status': 'error', 'message': 'Okänt användarnamn i rotationen'}), 400
    rotation[idx_a], rotation[idx_b] = rotation[idx_b], rotation[idx_a]
    data['uploader_rotation'] = rotation
    save_data(data)
    return jsonify({'status': 'ok', 'uploader_rotation': rotation})

@app.route('/api/admin/reset-password', methods=['POST'])
def admin_reset_password():
    """Lets David reset someone's password directly when they're locked out (e.g. still on the
    original seed password but typing it with the wrong case, or having just forgotten it) —
    without needing seed_users.py, which would reset *everyone's* password at once. Sets
    must_change_password back to True, same as a fresh seed account, so a reset password is
    always a temporary one the person is nudged to replace with something only they know on their
    next login — not a permanent shared secret sitting in chat history."""
    payload = request.json or {}
    requester, data = _require_admin()
    if not requester:
        return _auth_error()
    target = find_user(data, payload.get('target_username'))
    if not target:
        return jsonify({'status': 'error', 'message': 'Okänd användare'}), 404
    new_password = (payload.get('new_password') or '').strip()
    if not new_password:
        return jsonify({'status': 'error', 'message': 'Nytt lösenord krävs'}), 400
    target['password_hash'] = generate_password_hash(new_password)
    target['must_change_password'] = True
    save_data(data)
    return jsonify({'status': 'ok'})

@app.route('/api/admin/coupon/update', methods=['POST'])
def admin_update_coupon():
    """Admin edit of an already-saved coupon (asked for directly: "administrera en lapp som
    ligger"). Edits in place: team names, picks, M marker, settled result, system type, uploader
    and optionally a new photo. Unlike /api/coupon/save this keeps everything else on the week
    (created_at, official_result, the push 'notified' flags, match_id/match_start per row), never
    fires the "new coupon" push, and the client never advances the uploader rotation for it."""
    payload = request.json or {}
    requester, data = _require_admin()
    if not requester:
        return _auth_error()
    week = next((w for w in data.get('weeks', []) if w.get('id') == payload.get('id')), None)
    if not week:
        return jsonify({'status': 'error', 'message': 'Kupongen finns inte längre'}), 404
    rows_in = payload.get('rows')
    if not isinstance(rows_in, list) or not rows_in:
        return jsonify({'status': 'error', 'message': 'Raderna saknas'}), 400

    old_rows = {r.get('row_num'): r for r in week.get('rows', [])}
    new_rows = []
    for r in rows_in:
        picks = [s for s in ('1', 'X', '2') if s in (r.get('picks') or [])]
        if not picks:
            return jsonify({'status': 'error', 'message': f'Rad {r.get("row_num")} saknar tecken'}), 400
        settled = r.get('settled_result')
        new_rows.append({
            **old_rows.get(r.get('row_num'), {}),
            'row_num': r.get('row_num'),
            'home': str(r.get('home') or '').strip(),
            'away': str(r.get('away') or '').strip(),
            'picks': picks,
            'settled_result': settled if settled in ('1', 'X', '2') else None,
            'marked': bool(r.get('marked')),
        })
    week['rows'] = new_rows

    if payload.get('system_type') is not None:
        week['system_type'] = str(payload.get('system_type')).strip() or 'Enkelrad'
    if payload.get('uploaded_by_username'):
        target = find_user(data, payload.get('uploaded_by_username'))
        if not target:
            return jsonify({'status': 'error', 'message': 'Okänd användare'}), 400
        week['uploaded_by'] = target.get('display_name') or target.get('username')
        week['uploaded_by_username'] = target.get('username')

    image_b64 = payload.get('image_base64')
    if image_b64:
        try:
            store_coupon_image(week['id'], base64.b64decode(image_b64))
            week['has_image'] = True
        except Exception as e:
            print(f'admin_update_coupon: failed to store image ({e})')
            return jsonify({'status': 'error', 'message': 'Kunde inte spara den nya bilden'}), 400

    week['edited_at'] = datetime.now(timezone.utc).isoformat()
    week['edited_by'] = requester.get('username')
    save_data(data)
    return jsonify({'status': 'ok', 'week': week})

@app.route('/api/admin/push-broadcast', methods=['POST'])
def admin_push_broadcast():
    payload = request.json or {}
    requester, data = _require_admin()
    if not requester:
        return _auth_error()
    title = (payload.get('title') or '').strip()
    body = (payload.get('body') or '').strip()
    if not title or not body:
        return jsonify({'status': 'error', 'message': 'Titel och text krävs'}), 400
    targets = payload.get('targets')  # list of usernames, or 'all'/omitted for everyone
    all_users = data.get('users', [])
    if not targets or targets == 'all':
        target_users = all_users
    else:
        target_set = {t.lower() for t in targets}
        target_users = [u for u in all_users if (u.get('username') or '').lower() in target_set]
    would_reach = sum(len(u.get('push_subscriptions') or []) for u in target_users)
    delivery = {}
    if broadcast_push({'users': target_users}, title=title, body=body, tag='admin-broadcast', results_out=delivery, log_data=data):
        by_username = {u.get('username'): u for u in target_users}
        for u in all_users:
            if u.get('username') in by_username:
                u['push_subscriptions'] = by_username[u.get('username')]['push_subscriptions']
    save_data(data)  # always, not just on a dropped subscription — the push-log entry needs saving too
    return jsonify({'status': 'ok', 'targeted_users': len(target_users), 'would_reach_devices': would_reach, 'delivery': delivery})

@app.route('/api/push/debug', methods=['POST'])
def push_debug():
    """Diagnostic-only sink for subscribeToPush()'s client-side stages — added specifically
    because every user showed 0 stored push_subscriptions with no way to tell why (mobile
    Safari's console isn't practically reachable without a Mac + USB). Just logs; nothing
    persisted, nothing this can break."""
    payload = request.json or {}
    print(f"push_debug: user={payload.get('username')} stage={payload.get('stage')} "
          f"detail={payload.get('detail')!r} ua={payload.get('ua')!r}")
    return jsonify({'status': 'ok'})

@app.route('/api/push/subscribe', methods=['POST'])
def push_subscribe():
    # Deliberately still open (no token): ensurePushSubscription() also repairs subscriptions on
    # devices whose login has expired, using the stryk_push_identity marker. The worst anyone can
    # do here is make their own browser receive the group's notifications, which hold nothing
    # beyond what the public Kupong tab already shows.
    payload = request.json or {}
    username = payload.get('username')
    subscription = payload.get('subscription')
    if not username or not subscription:
        return jsonify({'status': 'error', 'message': 'Missing username or subscription'}), 400
    data = load_data()
    user = find_user(data, username)
    if not user:
        return jsonify({'status': 'error', 'message': 'Unknown user'}), 404
    subs = user.setdefault('push_subscriptions', [])
    # De-dupe by endpoint — re-logging-in on the same device/browser shouldn't pile up duplicate
    # subscriptions (each of which would otherwise get its own push, i.e. duplicate notifications).
    endpoint = subscription.get('endpoint')
    subs[:] = [s for s in subs if s.get('endpoint') != endpoint]
    subs.append(subscription)
    save_data(data)
    print(f'push_subscribe: stored subscription for {username} ({len(subs)} total for this user)')
    return jsonify({'status': 'ok'})

@app.route('/api/coupon/image/<week_id>', methods=['GET', 'DELETE'])
def coupon_image(week_id):
    if request.method == 'DELETE':
        user, _ = _require_login()
        if not user:
            return _auth_error()
        delete_coupon_image(week_id)
        return jsonify({'status': 'ok'})
    result = get_coupon_image(week_id)
    if result is None:
        return '', 404
    img_bytes, mime_type = result
    return Response(img_bytes, mimetype=mime_type)


# ── HÄSTARNA (V75) ──
# A separate V75 coupon tracker, visible only to HORSE_VIEWERS and uploadable only by an admin.
# Data lives in its own document (stryk_horses / horse_data.json), never in stryk_state: that one
# is overwritten wholesale by every client /api/save, and its contents go out to every viewer via
# /api/data — neither of which should touch or expose these coupons.
# Live data comes from ATG's public (undocumented) racinginfo API, fetched server-side and cached.
# Verified against a real V75 on 2026-11-28: /products/V75 lists the open/ongoing game ids, and
# /games/<id> has the 7 legs in order with every start's number, horse, driver, scratched flag,
# vinnare odds (hundredths: 2009 = 20.09) and, once a leg is decided, result.place.
HORSE_VIEWERS = ('david', 'tommy')
HORSE_DATA_FILE = os.path.join(os.path.dirname(__file__), 'horse_data.json')
ATG_API = 'https://www.atg.se/services/racinginfo/v1/api'
V75_GAME_ID_RE = re.compile(r'^V75_\d{4}-\d{2}-\d{2}_\d+_\d+$')
V75_LEGS = 7
_atg_cache = {}  # path -> (fetched_at_monotonic, json)

def load_horse_data():
    db = get_db()
    if db is not None:
        doc = db.stryk_horses.find_one({'_id': 'current'})
        if doc:
            doc.pop('_id')
            doc.setdefault('coupons', [])
            return doc
        return {'coupons': []}
    if os.path.exists(HORSE_DATA_FILE):
        with open(HORSE_DATA_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
        data.setdefault('coupons', [])
        return data
    return {'coupons': []}

def save_horse_data(data):
    db = get_db()
    if db is not None:
        db.stryk_horses.replace_one({'_id': 'current'}, {'_id': 'current', **data}, upsert=True)
    else:
        with open(HORSE_DATA_FILE, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)

def _require_horse_viewer():
    user, _ = _require_login()
    if user is not None and user.get('username', '').lower() not in HORSE_VIEWERS:
        g.auth_status = 403
        return None
    return user

def atg_get(path, max_age):
    hit = _atg_cache.get(path)
    if hit and time.monotonic() - hit[0] < max_age:
        return hit[1]
    import requests as req
    r = req.get(ATG_API + path, headers={'User-Agent': 'Mozilla/5.0 (StryketBoys)', 'Accept': 'application/json'}, timeout=15)
    r.raise_for_status()
    data = r.json()
    _atg_cache[path] = (time.monotonic(), data)
    return data

def trim_v75_game(game):
    """The raw game is ~300KB; the UI only needs this. Legs are numbered by their position in
    the game (avdelning 1-7), not by the race number on the day's card."""
    legs = []
    for i, race in enumerate(game.get('races') or [], start=1):
        starts = []
        for s in race.get('starts') or []:
            pools = s.get('pools') or {}
            driver = s.get('driver') or {}
            starts.append({
                'number': s.get('number'),
                'horse': (s.get('horse') or {}).get('name') or '',
                'driver': ' '.join(x for x in (driver.get('firstName'), driver.get('lastName')) if x),
                'scratched': bool(s.get('scratched')),
                'place': (s.get('result') or {}).get('place'),
                'odds': (pools.get('vinnare') or {}).get('odds'),
                # Once the race is run: the settled vinnare odds as a plain decimal (20.09) —
                # verified against a real decided race, where this matched pools.vinnare.odds 2009.
                'final_odds': (s.get('result') or {}).get('finalOdds'),
                'bet_distribution': (pools.get('V75') or {}).get('betDistribution'),
            })
        finished = race.get('status') == 'results'
        legs.append({
            'leg': i,
            'name': race.get('name') or '',
            'start_time': race.get('startTime'),
            'status': race.get('status'),
            'finished': finished,
            'winners': [s['number'] for s in starts if finished and s['place'] == 1],
            'starts': starts,
        })
    return {'id': game.get('id'), 'status': game.get('status'), 'legs': legs}

def get_v75_game(game_id):
    """Trimmed game, cached: 20s while anything is still running, a day once fully decided."""
    path = f'/games/{game_id}'
    hit = _atg_cache.get(path)
    max_age = 86400 if hit and hit[1].get('status') == 'results' else 20
    return trim_v75_game(atg_get(path, max_age))

def current_v75_game_id():
    prod = atg_get('/products/V75', 300)
    upcoming = prod.get('upcoming') or []
    return upcoming[0].get('id') if upcoming else None

def build_v75_prompt(game):
    lines = []
    for leg in game['legs']:
        horses = ', '.join(f"{s['number']} {s['horse']}" for s in leg['starts'])
        lines.append(f"Avd {leg['leg']}: {horses}")
    starters = '\n'.join(lines)
    return f"""This image is a screenshot of a Swedish V75 horse racing coupon from ATG. It has {V75_LEGS} legs ("avdelningar", labelled Avd 1 to Avd {V75_LEGS}).
For every leg, work out exactly which horses (by start number) are selected on the coupon. Selections may be shown as a list of numbers next to each leg, or as a grid of numbers where the selected ones are highlighted or filled in. If a leg shows that every horse is selected (for example the word "Alla"), answer ALLA for that leg.

For reference, these are the starters in each leg today (start number and horse name):
{starters}

Go leg by leg, in order. For each leg write one short line describing what you see, then immediately on the next line write exactly:
AVD <leg number> | <selected start numbers separated by commas, or ALLA>
Output exactly {V75_LEGS} AVD lines, one per leg."""

V75_LINE_RE = re.compile(r'^\s*\**\s*AVD\s*(\d+)\s*\**\s*\|\s*(.+?)\s*$', re.IGNORECASE | re.MULTILINE)

def parse_v75_analysis(text, game):
    valid = {leg['leg']: {s['number'] for s in leg['starts']} for leg in game['legs']}
    runners = {leg['leg']: [s['number'] for s in leg['starts'] if not s['scratched']] for leg in game['legs']}
    picks = {}
    for m in V75_LINE_RE.finditer(text):
        leg = int(m.group(1))
        if leg not in valid or leg in picks:
            continue
        value = m.group(2)
        if 'ALLA' in value.upper():
            picks[leg] = sorted(runners[leg])
        else:
            picks[leg] = sorted({int(n) for n in re.findall(r'\d+', value) if int(n) in valid[leg]})
    return [{'leg': leg['leg'], 'picks': picks.get(leg['leg'], [])} for leg in game['legs']]

@app.route('/api/horse/coupons')
def horse_coupons():
    if not _require_horse_viewer():
        return _auth_error()
    return jsonify({'status': 'ok', 'coupons': load_horse_data().get('coupons', [])})

@app.route('/api/horse/game/<game_id>')
def horse_game(game_id):
    if not _require_horse_viewer():
        return _auth_error()
    if not V75_GAME_ID_RE.match(game_id):
        return jsonify({'status': 'error', 'message': 'Ogiltigt spel-id'}), 400
    try:
        return jsonify({'status': 'ok', 'game': get_v75_game(game_id)})
    except Exception as e:
        print(f'horse_game: ATG fetch failed for {game_id}: {e}')
        return jsonify({'status': 'error', 'message': 'Kunde inte hämta från ATG just nu'}), 502

@app.route('/api/horse/decode', methods=['POST'])
def horse_decode():
    """Prepares an editable V75 coupon preview for the current V75 game. With an image, Gemini
    reads the picks; without one (or if decoding fails) the preview comes back with no picks for
    manual entry — the start lists come from ATG either way, so manual entry is just tapping."""
    ref = secrets.token_hex(3)
    log_prefix = f'horse_decode [{ref}]'
    requester, _ = _require_admin()
    if not requester:
        return _auth_error()
    try:
        game_id = current_v75_game_id()
        if not game_id:
            return jsonify({'status': 'error', 'message': 'Hittade ingen öppen V75-omgång hos ATG.'}), 404
        game = get_v75_game(game_id)
    except Exception as e:
        print(f'{log_prefix}: ATG fetch failed: {e}')
        return jsonify({'status': 'error', 'message': 'Kunde inte hämta V75-omgången från ATG just nu.', 'ref': ref}), 502

    empty_legs = [{'leg': leg['leg'], 'picks': []} for leg in game['legs']]
    result = {'status': 'ok', 'game': game, 'legs': empty_legs, 'ref': ref}
    img = request.files.get('image')
    if not img:
        return jsonify(result)

    client = get_gemini()
    if client is None:
        result['decode_error'] = 'Servern saknar AI-nyckel — fyll i manuellt.'
        return jsonify(result)
    img_bytes = img.read()
    try:
        from google.genai import types as genai_types
        resp, used_model = _generate_content_with_retry(
            client,
            log_prefix=log_prefix,
            contents=[build_v75_prompt(game), genai_types.Part.from_bytes(data=img_bytes, mime_type=img.mimetype or 'image/jpeg')],
        )
        text = resp.text or ''
        print(f'--- {log_prefix} raw analysis ({used_model}) ---')
        print(text)
        print(f'--- {log_prefix} end raw analysis ---')
        legs = parse_v75_analysis(text, game)
        if not any(leg['picks'] for leg in legs):
            result['decode_error'] = 'AI:n hittade inga valda hästar — fyll i manuellt.'
        else:
            result['legs'] = legs
            result['model'] = used_model
    except DecodeModelsFailed as e:
        print(f'{log_prefix}: all models failed: {e}')
        result['decode_error'] = 'AI-tolkningen är överbelastad just nu — fyll i manuellt eller försök igen.'
    except Exception as e:
        print(f'{log_prefix}: decode failed: {type(e).__name__}: {e}')
        result['decode_error'] = 'AI-tolkningen misslyckades — fyll i manuellt.'
    return jsonify(result)

@app.route('/api/horse/save', methods=['POST'])
def horse_save():
    payload = request.json or {}
    requester, _ = _require_admin()
    if not requester:
        return _auth_error()
    game_id = payload.get('game_id') or ''
    if not V75_GAME_ID_RE.match(game_id):
        return jsonify({'status': 'error', 'message': 'Ogiltigt spel-id'}), 400
    legs = []
    for leg in payload.get('legs') or []:
        try:
            legs.append({'leg': int(leg.get('leg')), 'picks': sorted({int(n) for n in leg.get('picks') or []})})
        except (TypeError, ValueError):
            return jsonify({'status': 'error', 'message': 'Ogiltiga hästval'}), 400
    if len(legs) != V75_LEGS or any(not leg['picks'] for leg in legs):
        return jsonify({'status': 'error', 'message': f'Välj minst en häst i alla {V75_LEGS} avdelningar.'}), 400

    data = load_horse_data()
    coupons = data['coupons']
    coupon_id = payload.get('id') or f'horse-{secrets.token_hex(6)}'
    idx = next((i for i, c in enumerate(coupons) if c.get('id') == coupon_id), None)
    has_image = coupons[idx].get('has_image', False) if idx is not None else False
    if payload.get('image_base64'):
        try:
            store_coupon_image(coupon_id, base64.b64decode(payload['image_base64']))
            has_image = True
        except Exception as e:
            print(f'horse_save: failed to store image ({e})')
    coupon = {
        'id': coupon_id,
        'game_id': game_id,
        'legs': legs,
        'uploaded_by': requester.get('display_name') or requester.get('username'),
        'has_image': has_image,
        'created_at': datetime.now(timezone.utc).isoformat(),
    }
    if idx is None:
        coupons.append(coupon)
    else:
        coupons[idx] = coupon
    save_horse_data(data)
    return jsonify({'status': 'ok', 'coupon': coupon})

@app.route('/api/horse/delete', methods=['POST'])
def horse_delete():
    payload = request.json or {}
    requester, _ = _require_admin()
    if not requester:
        return _auth_error()
    coupon_id = payload.get('id')
    data = load_horse_data()
    data['coupons'] = [c for c in data['coupons'] if c.get('id') != coupon_id]
    save_horse_data(data)
    delete_coupon_image(coupon_id)
    return jsonify({'status': 'ok'})


# ── MATCH EVENTS (ESPN) ──
# Svenska Spel's draws API has only the score, no scorers or match clock. Asked for directly: tap
# a match to see who scored, when, cards etc. API-Football's free plan doesn't cover the current
# season, so this uses ESPN's public (undocumented, no key) soccer API — same trust level as the
# Svenska Spel API itself. Verified from Railway on 2026-12-19 against a live coupon: all 13 rows
# (Premier League + EFL) matched, with goals/assists/cards and the real clock.
# Host gotcha: site.api.espn.com answers 403 (Akamai) from Railway's IPs; site.web.api.espn.com
# serves the same JSON and works.
ESPN_API = 'https://site.web.api.espn.com/apis/site/v2/sports/soccer'
ESPN_LEAGUES = ('eng.1', 'eng.2', 'eng.3', 'eng.4', 'all')  # 'all' catches everything else
ESPN_DATE_TZ = ZoneInfo('America/New_York')  # ESPN's ?dates= day boundary is US Eastern
ESPN_UA = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36'
_espn_cache = {}       # key -> (fetched_at_monotonic, value)
_espn_match_map = {}   # (week_id, row_num) -> (fetched_at_monotonic, event dict or None)
_espn_lock = threading.Lock()

def _espn_cached(key, max_age, fetch):
    hit = _espn_cache.get(key)
    if hit and time.monotonic() - hit[0] < max_age:
        return hit[1]
    value = fetch()
    with _espn_lock:
        if len(_espn_cache) > 300:
            _espn_cache.clear()
        _espn_cache[key] = (time.monotonic(), value)
    return value

def _espn_get(path):
    import requests as req
    r = req.get(ESPN_API + path, headers={'User-Agent': ESPN_UA, 'Accept': 'application/json'}, timeout=10)
    r.raise_for_status()
    return r.json()

def espn_scoreboard(league, ymd, max_age=600):
    """One league's matches on one (US Eastern) date, trimmed to what matching + the fallback
    event list need."""
    def fetch():
        out = []
        for e in _espn_get(f'/{league}/scoreboard?dates={ymd}&limit=500').get('events') or []:
            comp = (e.get('competitions') or [{}])[0]
            sides = {c.get('homeAway'): c for c in comp.get('competitors') or []}
            if 'home' not in sides or 'away' not in sides:
                continue
            out.append({
                'id': e.get('id'), 'league': league, 'date': e.get('date'),
                'home': sides['home'].get('team', {}).get('displayName', ''),
                'away': sides['away'].get('team', {}).get('displayName', ''),
                'home_id': sides['home'].get('team', {}).get('id'),
                'away_id': sides['away'].get('team', {}).get('id'),
                'home_score': sides['home'].get('score'), 'away_score': sides['away'].get('score'),
                'status': (e.get('status') or {}),
                'details': comp.get('details') or [],
            })
        return out
    return _espn_cached(f'sb:{league}:{ymd}', max_age, fetch)

_TEAM_NOISE_RE = re.compile(r'\b(fc|afc|cf|sc|ac|utd|united|city|town|the|and)\b')
def _team_norm(name):
    import unicodedata
    s = unicodedata.normalize('NFD', (name or '').lower())
    s = ''.join(ch for ch in s if unicodedata.category(ch) != 'Mn').replace('&', ' ')
    s = _TEAM_NOISE_RE.sub(' ', s)
    return ' '.join(re.sub(r'[^a-z0-9 ]', ' ', s).split())

def _team_sim(a, b):
    a, b = _team_norm(a), _team_norm(b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if a in b or b in a:
        return 0.9
    ta, tb = set(a.split()), set(b.split())
    token = len(ta & tb) / max(len(ta), len(tb))
    return max(token, SequenceMatcher(None, a, b).ratio() * 0.9)

def find_espn_event(week, row):
    """The ESPN event for one coupon row: fuzzy team names (the coupon's own, e.g. "Hull" vs
    ESPN's "Hull City") plus kickoff within 3h. Cached per row; a miss is retried after 5 min."""
    key = (week.get('id'), row.get('row_num'))
    hit = _espn_match_map.get(key)
    if hit and (hit[1] is not None or time.monotonic() - hit[0] < 300):
        return hit[1]
    start = None
    try:
        start = datetime.fromisoformat(row['match_start']) if row.get('match_start') else None
    except ValueError:
        pass
    ymd = (start or datetime.now(timezone.utc)).astimezone(ESPN_DATE_TZ).strftime('%Y%m%d')
    best, best_score = None, 0.0
    failures = 0
    for league in ESPN_LEAGUES:
        try:
            events = espn_scoreboard(league, ymd)
        except Exception as e:
            print(f'espn: scoreboard {league} {ymd} failed ({e})')
            failures += 1
            continue
        for ev in events:
            if start and ev.get('date'):
                try:
                    ev_start = datetime.fromisoformat(ev['date'].replace('Z', '+00:00'))
                    if abs((ev_start - start).total_seconds()) > 3 * 3600:
                        continue
                except ValueError:
                    pass
            score = (_team_sim(row.get('home'), ev['home']) + _team_sim(row.get('away'), ev['away'])) / 2
            if score > best_score:
                best, best_score = ev, score
        if best_score >= 0.95:
            break
    if failures == len(ESPN_LEAGUES):
        raise RuntimeError(f'every ESPN scoreboard failed for {ymd}')  # ESPN down, not "no such match"
    found = best if best_score >= 0.6 else None
    _espn_match_map[key] = (time.monotonic(), found)
    return found

_SUB_RE = re.compile(r'(?:\.\s*|^)([^.]+?) replaces ([^.]+?)(?:\.|$)')
def _espn_event_entry(kind_raw, text, scoring, side, minute, names, short_text=''):
    t = (kind_raw or '').lower()
    entry = {'minute': minute or '', 'side': side}
    if scoring:
        entry['kind'] = 'goal'
        entry['player'] = names[0] if names else short_text
        if 'own' in t:
            entry['note'] = 'självmål'
        elif 'penalty' in t:
            entry['note'] = 'straff'
        elif len(names) > 1:
            entry['assist'] = names[1]
    elif 'penalty' in t and ('miss' in t or 'save' in t):
        entry.update(kind='pen_miss', player=names[0] if names else short_text)
    elif 'red' in t:
        entry.update(kind='red', player=names[0] if names else short_text)
    elif 'yellow' in t:
        entry.update(kind='yellow', player=names[0] if names else short_text)
    elif 'substitution' in t:
        m = _SUB_RE.search(text or '')
        if m:
            entry.update(kind='sub', player=m.group(1).strip(), out=m.group(2).strip())
        elif len(names) >= 2:
            entry.update(kind='sub', player=names[0], out=names[1])
        else:
            return None
    else:
        return None
    return entry

def espn_match_events(ev, max_age=None):
    """Timeline for one ESPN event: the summary's keyEvents (goals with assists, cards, subs),
    falling back to the scoreboard's goal/card details if the summary can't be had."""
    def state_of(status):
        typ = (status or {}).get('type') or {}
        return typ.get('state') or 'pre', typ.get('shortDetail') or typ.get('detail') or ''

    def fetch():
        summary = _espn_get(f"/{ev['league']}/summary?event={ev['id']}")
        comp = ((summary.get('header') or {}).get('competitions') or [{}])[0]
        sides = {c.get('homeAway'): c for c in comp.get('competitors') or []}
        home_id = sides.get('home', {}).get('team', {}).get('id') or ev['home_id']
        away_id = sides.get('away', {}).get('team', {}).get('id') or ev['away_id']
        state, detail = state_of(comp.get('status'))
        events = []
        for k in summary.get('keyEvents') or []:
            team_id = (k.get('team') or {}).get('id')
            side = 'home' if team_id == home_id else 'away' if team_id == away_id else None
            names = [((p.get('athlete') or {}).get('displayName')) for p in k.get('participants') or []]
            entry = _espn_event_entry((k.get('type') or {}).get('type') or (k.get('type') or {}).get('text'),
                                      k.get('text'), k.get('scoringPlay'), side,
                                      (k.get('clock') or {}).get('displayValue'), [n for n in names if n],
                                      k.get('shortText') or '')
            if entry:
                events.append(entry)
        return {
            'state': state, 'detail': detail,
            'home': {'name': sides.get('home', {}).get('team', {}).get('displayName') or ev['home'],
                     'score': sides.get('home', {}).get('score')},
            'away': {'name': sides.get('away', {}).get('team', {}).get('displayName') or ev['away'],
                     'score': sides.get('away', {}).get('score')},
            'events': events,
        }

    key = f"sum:{ev['id']}"
    hit = _espn_cache.get(key)
    if hit:
        age = time.monotonic() - hit[0]
        ttl = max_age if max_age is not None else {'in': 30, 'pre': 300}.get(hit[1].get('state'), 6 * 3600)
        if age < ttl:
            return hit[1]
    try:
        return _espn_cached(key, 0, fetch)
    except Exception as e:
        print(f"espn: summary {ev['league']}/{ev['id']} failed ({e}) — using scoreboard details")
    # Fallback: the scoreboard's own details (goals + cards, no assists/subs), refreshed often.
    ymd = datetime.fromisoformat(ev['date'].replace('Z', '+00:00')).astimezone(ESPN_DATE_TZ).strftime('%Y%m%d')
    fresh = next((x for x in espn_scoreboard(ev['league'], ymd, max_age=30) if x['id'] == ev['id']), ev)
    state, detail = state_of(fresh.get('status'))
    events = []
    for d in fresh.get('details') or []:
        team_id = (d.get('team') or {}).get('id')
        side = 'home' if team_id == fresh['home_id'] else 'away' if team_id == fresh['away_id'] else None
        kind = ((d.get('type') or {}).get('text') or '')
        if d.get('ownGoal'):
            kind += ' own'
        if d.get('penaltyKick'):
            kind += ' penalty'
        entry = _espn_event_entry(kind, '', d.get('scoringPlay'), side, (d.get('clock') or {}).get('displayValue'),
                                  [a.get('displayName') for a in d.get('athletesInvolved') or [] if a.get('displayName')])
        if entry:
            events.append(entry)
    return {'state': state, 'detail': detail,
            'home': {'name': fresh['home'], 'score': fresh.get('home_score')},
            'away': {'name': fresh['away'], 'score': fresh.get('away_score')},
            'events': events}


# ── Finished matches' events, persisted ──
# Asked for directly: once a match is over its timeline can't change, so it's stored and served
# from the database instead of ESPN — survives redeploys, and keeps Historik's scorers even if
# ESPN ever drops old matches or changes its API. Own collection (`stryk_match_events`, `_id`
# "<week_id>:<row_num>"), like the photos, because the main stryk_state document is overwritten
# wholesale by every client /api/save. JSON fallback: gitignored match_events.json.
MATCH_EVENTS_FILE = os.path.join(os.path.dirname(__file__), 'match_events.json')
EVENTS_FINAL_AFTER = timedelta(hours=3)  # from kickoff: ESPN has settled late scorer corrections
EVENTS_BACKFILL_PER_CYCLE = 5            # gentle on ESPN while catching up on old weeks
_stored_event_keys = None                # set of stored keys, loaded lazily
_match_events_lock = threading.Lock()

def _match_events_key(week_id, row_num):
    return f'{week_id}:{row_num}'

def _load_events_file():
    if os.path.exists(MATCH_EVENTS_FILE):
        with open(MATCH_EVENTS_FILE, 'r', encoding='utf-8') as f:
            return json.load(f)
    return {}

def stored_event_keys():
    global _stored_event_keys
    if _stored_event_keys is None:
        db = get_db()
        if db is not None:
            _stored_event_keys = {d['_id'] for d in db.stryk_match_events.find({}, {'_id': 1})}
        else:
            _stored_event_keys = set(_load_events_file())
    return _stored_event_keys

def get_stored_match_events(key):
    if key not in stored_event_keys():
        return None
    db = get_db()
    if db is not None:
        doc = db.stryk_match_events.find_one({'_id': key})
        return doc.get('data') if doc else None
    return (_load_events_file().get(key) or {}).get('data')

def store_match_events(key, payload, espn_id=None):
    doc = {'data': payload, 'espn_id': espn_id, 'saved_at': datetime.now(timezone.utc).isoformat()}
    with _match_events_lock:
        db = get_db()
        if db is not None:
            db.stryk_match_events.replace_one({'_id': key}, {'_id': key, **doc}, upsert=True)
        else:
            all_docs = _load_events_file()
            all_docs[key] = doc
            with open(MATCH_EVENTS_FILE, 'w', encoding='utf-8') as f:
                json.dump(all_docs, f, ensure_ascii=False)
        stored_event_keys().add(key)
    print(f'match events stored: {key} ({"found" if payload.get("found") else "not on ESPN"})')

def _since_kickoff(row):
    try:
        return datetime.now(timezone.utc) - datetime.fromisoformat((row.get('match_start') or '').replace('Z', '+00:00'))
    except ValueError:
        return None

def _match_is_final(row, ev=None):
    """Over (settled, or the draw says so), and long enough ago (EVENTS_FINAL_AFTER from
    kickoff) that ESPN won't still be correcting it."""
    age = _since_kickoff(row)
    if age is None or age < EVENTS_FINAL_AFTER:
        return False
    return bool(row.get('settled_result')) or (ev is not None and _looks_finished(ev))

def match_events_for_row(week, row):
    """What /api/match-events serves: the stored copy if there is one, else live from ESPN —
    storing it once the match is final. Raises if ESPN is unreachable."""
    key = _match_events_key(week.get('id'), row.get('row_num'))
    stored = get_stored_match_events(key)
    if stored is not None:
        return stored
    ev = find_espn_event(week, row)
    age = _since_kickoff(row)
    if not ev:
        payload = {'found': False}
        # Store a miss only for a match over a day old — a fresh miss may just be ESPN lagging.
        if age is not None and age > timedelta(days=1):
            store_match_events(key, payload)
        return payload
    payload = {'found': True, **espn_match_events(ev)}
    # ESPN itself says it's over, and kickoff was EVENTS_FINAL_AFTER ago: final, store it.
    if payload.get('state') == 'post' and age is not None and age >= EVENTS_FINAL_AFTER:
        store_match_events(key, payload, ev.get('id'))
    return payload

def persist_finished_match_events(data):
    """Poller step: store the timeline of every finished match nobody happened to open, a few
    per cycle, so Historik keeps its scorers regardless of ESPN. Includes weeks from before this
    shipped (a gradual backfill)."""
    done = 0
    keys = stored_event_keys()
    for week in sorted(data.get('weeks', []), key=lambda w: w.get('created_at') or '', reverse=True):
        product = week.get('product', 'stryktipset')
        draw = _draw_cache.get(product, {}).get(week.get('draw_number')) or {}
        events_by_id = {ev['match_id']: ev for ev in draw.get('events', []) if ev.get('match_id')}
        for row in week.get('rows') or []:
            if done >= EVENTS_BACKFILL_PER_CYCLE:
                return
            key = _match_events_key(week.get('id'), row.get('row_num'))
            if key in keys or not _match_is_final(row, events_by_id.get(row.get('match_id'))):
                continue
            try:
                payload = match_events_for_row(week, row)
            except Exception as e:
                print(f'persist_finished_match_events: {key} failed ({e}) — retrying next cycle')
                return  # ESPN trouble: stop for this cycle
            done += 1
            if key not in keys:
                print(f'persist_finished_match_events: {key} not stored yet (state {payload.get("state")})')


# ── ROUTES ──

@app.route('/')
def index():
    return render_template('index.html')

@app.route('/api/match-events')
def match_events():
    """Goal scorers, cards and subs for one coupon row (ESPN, see "MATCH EVENTS" above). Open
    like /api/draw — viewing the app never needs a login."""
    week_id = request.args.get('week_id', '')
    try:
        row_num = int(request.args.get('row', ''))
    except ValueError:
        return jsonify({'status': 'error', 'message': 'Ogiltig rad'}), 400
    week = next((w for w in load_data().get('weeks', []) if w.get('id') == week_id), None)
    row = next((r for r in (week or {}).get('rows', []) if r.get('row_num') == row_num), None)
    if not row:
        return jsonify({'status': 'error', 'message': 'Hittade inte raden'}), 404
    try:
        return jsonify({'status': 'ok', **match_events_for_row(week, row)})
    except Exception as e:
        print(f'match_events: {week_id} row {row_num} failed ({e})')
        return jsonify({'status': 'error', 'message': 'Kunde inte hämta matchhändelser just nu'}), 502

@app.route('/api/data')
def get_data():
    return jsonify(public_data(load_data()))

@app.route('/api/save', methods=['POST'])
def save():
    try:
        requester, existing = _require_login()
        if not requester:
            return _auth_error()
        data = request.json
        if not isinstance(data, dict):
            return jsonify({'status': 'error', 'message': 'Ogiltig data'}), 400
        # The user records are always the server's own copy, never the client's. The client only
        # ever gets a stripped-down view of them (public_data()), so writing its copy back used to
        # silently erase server-only fields on every ordinary save (push_subscriptions,
        # goal_notifications_enabled and last_active were each lost this way at some point). It
        # was also a privilege hole: a client could send `is_admin: true` for itself. The frontend
        # never edits users through this endpoint — everything user-related has its own endpoint.
        data['users'] = existing.get('users', [])
        # Same for the hand-entered payout: it only changes through /api/coupon/payout, so a client
        # that loaded before it was entered mustn't wipe it with its older copy of the week.
        server_weeks = {w.get('id'): w for w in existing.get('weeks', [])}
        for w in data.get('weeks') or []:
            old = server_weeks.get(w.get('id')) or {}
            for field in MANUAL_MONEY_FIELDS:
                if field in old:
                    w[field] = old[field]
                else:
                    w.pop(field, None)
        save_data(data)
        return jsonify({'status': 'ok'})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500

@app.route('/api/login', methods=['POST'])
def login():
    payload = request.json or {}
    data = load_data()
    user = find_user(data, payload.get('username'))
    if not user or not check_password_hash(user.get('password_hash', ''), payload.get('password', '')):
        return jsonify({'status': 'error', 'message': 'Fel användarnamn eller lösenord'}), 401
    # Tracked for lookup only — deliberately not surfaced anywhere in the UI.
    user['last_login'] = datetime.now(timezone.utc).isoformat()
    save_data(data)
    must_change = user.get('must_change_password', False)
    return jsonify({
        'status': 'ok',
        'username': user['username'],
        'display_name': user['display_name'],
        'must_change_password': must_change,
        # No token until the seed/reset password has been changed — /api/change-password issues it.
        'token': None if must_change else issue_token(user),
    })

@app.route('/api/change-password', methods=['POST'])
def change_password():
    payload = request.json or {}
    data = load_data()
    user = find_user(data, payload.get('username'))
    if not user or not check_password_hash(user.get('password_hash', ''), payload.get('current_password', '')):
        return jsonify({'status': 'error', 'message': 'Fel nuvarande lösenord'}), 401
    new_password = (payload.get('new_password') or '').strip()
    if len(new_password) < 4:
        return jsonify({'status': 'error', 'message': 'Nytt lösenord måste vara minst 4 tecken'}), 400
    user['password_hash'] = generate_password_hash(new_password)
    user['must_change_password'] = False
    save_data(data)
    # The new password hash changes the token fingerprint, so every older token for this user
    # stops working; this fresh one is the only valid session.
    return jsonify({'status': 'ok', 'token': issue_token(user)})

def _result_for(product, draw):
    """Only hand back a cached result if it actually matches the requested draw."""
    draw_number = (draw or {}).get('draw_number')
    if not draw_number:
        return None
    return _result_cache[product].get(draw_number)

@app.route('/api/draw')
def get_draw():
    product = request.args.get('product', 'stryktipset')
    if product not in PRODUCTS:
        product = 'stryktipset'
    draw_number = request.args.get('draw_number', type=int)
    if draw_number:
        draw = _draw_cache[product].get(draw_number) or fetch_draw(product, draw_number=draw_number)
    else:
        draw = current_draw(product)
    last = _last_scraped[product]
    return jsonify({'draw': draw, 'last_updated': last.isoformat() if last else None, 'has_live': has_live_match(draw), 'result': _result_for(product, draw)})

@app.route('/api/refresh-draw', methods=['POST'])
def refresh_draw():
    product = request.args.get('product', 'stryktipset')
    if product not in PRODUCTS:
        product = 'stryktipset'
    draw_number = request.args.get('draw_number', type=int)
    draw = fetch_draw(product, draw_number=draw_number) if draw_number else fetch_draw(product)
    last = _last_scraped[product]
    if draw and draw.get('draw_number'):
        fetch_result(product, draw['draw_number'])
    return jsonify({'draw': draw, 'last_updated': last.isoformat() if last else None, 'has_live': has_live_match(draw), 'result': _result_for(product, draw)})

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5003))
    app.run(debug=True, port=port)
