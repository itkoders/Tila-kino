# -*- coding: utf-8 -*-
"""Flask ilova: Telegram webhook, health, to'lov callbacki, cron va sayt (companion website).
Gunicorn:  gunicorn app:app --bind 0.0.0.0:$PORT --workers 1 --threads 4"""
import hmac
import json
import logging
import os
import threading
import time

from flask import Flask, Response, abort, jsonify, render_template, request

import db
import handlers
import scheduler
import services as sv
import tg
from config import cfg
from payment_providers import PROVIDERS

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("tilakino.app")

VIDEO_EXT = (".mp4", ".webm", ".ogg", ".mov")
_CUSTOM_EMOJI_FILES = {}
_CUSTOM_EMOJI_LOCK = threading.Lock()


def fetch_poster(file_id):  # testlarda almashtiriladi
    info = tg.get_file(file_id)
    return tg.download_file(info["file_path"])


def init_database():
    try:
        db.init()
        db.init_schema()
        return True
    except Exception:
        log.exception("DB ishga tushmadi (DATABASE_URL ni tekshiring)")
        return False


def register_webhook():
    """Webhookni haqiqiy Render URL bilan o'rnatadi. Token log'ga tushmaydi."""
    if cfg.problems() or not cfg.base_url:
        log.warning("webhook o'rnatilmadi: sozlama yetarli emas")
        return False
    try:
        tg.set_webhook(f"{cfg.base_url}/webhook", cfg.webhook_secret)
        log.info("webhook o'rnatildi: %s/webhook", cfg.base_url)
        return True
    except tg.TgError as e:
        log.error("webhook o'rnatilmadi: %s", e.description)
        return False


def public_movie(m, with_eps=True):
    d = {"code": m["code"], "kind": m["kind"], "title": m["title"], "year": m["year"], "country": m["country"],
         "genre": m["genre"], "language": m["language"], "description": m["description"], "rating": m["rating"],
         "views": m["views"], "poster": f"/poster/{m['code']}" if m["poster_file_id"] else None, "watch_url": None,
         "episodes": []}
    if m["kind"] == "movie":
        v = sv.web_variant(movie_id=m["id"])
        d["watch_url"] = v["external_url"] if v else None
    elif with_eps:
        for e in sv.list_episodes(m["id"]):
            v = sv.web_variant(episode_id=e["id"])
            d["episodes"].append({"id": e["id"], "season": e["season"], "number": e["number"], "title": e["title"],
                                  "description": e["description"], "watch_url": v["external_url"] if v else None})
    return d


def create_app():
    app = Flask(__name__, template_folder=os.path.dirname(os.path.abspath(__file__)))
    app.config["JSON_AS_ASCII"] = False
    state = {"db_ok": init_database()}
    if state["db_ok"]:
        try:
            saved_map = sv.get_setting("custom_emoji_map")
            if saved_map:
                cfg.custom_emoji_map.update({str(k): str(v) for k, v in json.loads(saved_map).items()
                                             if str(k) and str(v).isdigit()})
        except (ValueError, TypeError):
            log.warning("DB custom emoji sozlamasi xato")

    @app.after_request
    def headers(resp):
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "same-origin"
        return resp

    # ---------------------------------------------------------------- health
    @app.get("/health")
    @app.get("/healthz")
    def health():
        db_ok = True
        try:
            db.one("SELECT 1 AS x")
        except Exception:
            db_ok = False
        telegram = {"checked": False, "webhook_registered": False, "webhook_url_matches": False,
                    "pending_updates": None, "last_error": None}
        if not cfg.problems():
            try:
                info = tg.call("getWebhookInfo")
                actual_url = (info.get("url") or "").rstrip("/")
                expected_url = f"{cfg.base_url}/webhook" if cfg.base_url else ""
                telegram.update({
                    "checked": True,
                    "webhook_registered": bool(actual_url),
                    "webhook_url_matches": bool(expected_url and actual_url == expected_url),
                    "pending_updates": info.get("pending_update_count", 0),
                    "last_error": info.get("last_error_message"),
                })
            except Exception as exc:
                # Telegram vaqtincha ishlamasa ham DB holati ko'rsatiladi.
                telegram["last_error"] = f"Telegram API tekshiruvi bajarilmadi: {type(exc).__name__}"
        body = {"status": "ok" if db_ok else "db_error", "db": db_ok, "bot_configured": not cfg.problems(),
                "telegram": telegram, "problems": cfg.problems(), "warnings": cfg.warnings()}
        return jsonify(body), (200 if db_ok else 503)

    # ---------------------------------------------------------------- webhook
    @app.post("/webhook")
    def webhook():
        if cfg.problems():
            return jsonify({"error": "bot sozlanmagan", "problems": cfg.problems()}), 503
        got = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not hmac.compare_digest(got.encode(), cfg.webhook_secret.encode()):
            return jsonify({"error": "forbidden"}), 403
        upd = request.get_json(silent=True)
        if not isinstance(upd, dict) or not isinstance(upd.get("update_id"), int):
            return jsonify({"error": "malformed update"}), 400
        try:
            first = sv.claim_update(upd["update_id"])
        except Exception:
            log.exception("update'ni qayd etib bo'lmadi (DB xatosi)")
            return jsonify({"error": "db error"}), 503  # Telegram keyinroq qayta yuboradi
        if not first:
            return jsonify({"ok": True, "duplicate": True})
        try:
            update_kind = "callback_query" if "callback_query" in upd else "message" if "message" in upd else "other"
            log.info("Telegram update boshlandi: id=%s turi=%s", upd["update_id"], update_kind)
            handlers.handle_update(upd)
            log.info("Telegram update yakunlandi: id=%s turi=%s", upd["update_id"], update_kind)
        except Exception:
            log.exception("update qayta ishlashda xato; Telegram qayta yuborishi uchun update bo'shatildi")
            try:
                sv.release_update(upd["update_id"])
            except Exception:
                log.exception("update qayta urinish uchun bo'shatilmadi")
            return jsonify({"error": "update processing failed"}), 500
        return jsonify({"ok": True})

    # ---------------------------------------------------------------- to'lov callbacki
    @app.post("/payments/callback/<name>")
    def payment_callback(name):
        prov = PROVIDERS.get(name)
        if not prov:
            return jsonify({"error": "unknown provider"}), 404
        if not prov.configured():
            return jsonify({"error": "provider sozlanmagan"}), 501
        body = request.get_data()
        if not prov.verify(request.headers, body):
            return jsonify({"error": "bad signature"}), 403
        try:
            reference, amount, txn = prov.parse(body)
        except Exception:
            return jsonify({"error": "malformed"}), 400
        try:
            status, p = sv.auto_confirm(reference, amount, txn)
        except Exception:
            log.exception("to'lov callbackida DB xatosi")
            return jsonify({"error": "db error"}), 503
        if status == "approved":
            handlers.notify_payment(p)
        code = {"approved": 200, "duplicate": 200, "not_found": 404, "not_pending": 409,
                "amount_mismatch": 422, "bad_request": 400}.get(status, 400)
        return jsonify({"status": status}), code

    # ---------------------------------------------------------------- cron
    @app.route("/cron/tick", methods=["GET", "POST"])
    def cron_tick():
        if not cfg.cron_secret:
            return jsonify({"error": "CRON_SECRET sozlanmagan"}), 501
        key = request.headers.get("X-Cron-Key") or request.args.get("key", "")
        if not hmac.compare_digest(key.encode(), cfg.cron_secret.encode()):
            return jsonify({"error": "forbidden"}), 403
        return jsonify(scheduler.tick(handlers.send_reminder))

    # ---------------------------------------------------------------- sayt
    @app.get("/")
    def site_index():
        q = (request.args.get("q") or "").strip()[:80]
        kind = request.args.get("kind") if request.args.get("kind") in ("movie", "series") else None
        if q:
            items, total = sv.search_catalog(q, 0, 20, kind=kind)
        else:
            items, total = sv.list_catalog(kind, 0, 20)
        return render_template("index.html", items=items, total=total, q=q, kind=kind, bot=cfg.bot_username)

    @app.get("/movie/<code>")
    def site_movie(code):
        m = sv.get_movie_by_code(code)
        if not m:
            abort(404)
        d = public_movie(m)
        cur = None
        if m["kind"] == "series" and d["episodes"]:
            want = request.args.get("ep", type=int)
            cur = next((e for e in d["episodes"] if e["id"] == want), d["episodes"][0])
        url = d["watch_url"] if m["kind"] == "movie" else (cur["watch_url"] if cur else None)
        is_file = bool(url) and url.lower().split("?")[0].endswith(VIDEO_EXT)
        return render_template("movie.html", m=d, cur=cur, url=url, is_file=is_file, bot=cfg.bot_username)

    @app.get("/api/catalog")
    def api_catalog():
        q = (request.args.get("q") or "").strip()[:80]
        page = max(0, request.args.get("page", 0, type=int))
        kind = request.args.get("kind") if request.args.get("kind") in ("movie", "series") else None
        if q:
            items, total = sv.search_catalog(q, page, 20, kind=kind)
        else:
            items, total = sv.list_catalog(kind, page, 20)
        return jsonify({"total": total, "page": page, "items": [public_movie(m, with_eps=False) for m in items]})

    @app.get("/api/movie/<code>")
    def api_movie(code):
        m = sv.get_movie_by_code(code)
        if not m:
            return jsonify({"error": "not found"}), 404
        return jsonify(public_movie(m))

    @app.get("/api/custom-emojis")
    def api_custom_emojis():
        """Mini App uchun sozlangan Telegram custom emoji fayllari."""
        if not cfg.custom_emoji_map or cfg.problems():
            return jsonify({})
        ids = list(dict.fromkeys(cfg.custom_emoji_map.values()))
        try:
            stickers = tg.call("getCustomEmojiStickers", custom_emoji_ids=ids)
            by_id = {s.get("custom_emoji_id"): s for s in stickers if s.get("custom_emoji_id")}
            result = {}
            for symbol, emoji_id in cfg.custom_emoji_map.items():
                sticker = by_id.get(emoji_id)
                if not sticker:
                    continue
                fmt = sticker.get("format", "static")
                # Brauzer WebP va WebM ni bevosita ko'rsata oladi.
                if fmt not in ("static", "video"):
                    continue
                result[symbol] = {"url": f"/custom-emoji/{emoji_id}", "format": fmt}
            return jsonify(result), 200, {"Cache-Control": "public, max-age=300"}
        except Exception as exc:
            log.warning("custom emoji ro'yxati olinmadi: %s", type(exc).__name__)
            return jsonify({})

    @app.get("/custom-emoji/<emoji_id>")
    def custom_emoji_file(emoji_id):
        if not emoji_id.isdigit() or emoji_id not in cfg.custom_emoji_map.values() or cfg.problems():
            abort(404)
        now = time.time()
        with _CUSTOM_EMOJI_LOCK:
            cached = _CUSTOM_EMOJI_FILES.get(emoji_id)
            if cached and now - cached[0] < 3600:
                data, ctype = cached[1], cached[2]
                return Response(data, mimetype=ctype, headers={"Cache-Control": "public, max-age=86400"})
        try:
            stickers = tg.call("getCustomEmojiStickers", custom_emoji_ids=[emoji_id])
            if not stickers:
                abort(404)
            info = tg.get_file(stickers[0]["file_id"])
            data, ctype = tg.download_file(info["file_path"])
            with _CUSTOM_EMOJI_LOCK:
                _CUSTOM_EMOJI_FILES[emoji_id] = (now, data, ctype)
            return Response(data, mimetype=ctype, headers={"Cache-Control": "public, max-age=86400"})
        except Exception:
            log.exception("custom emoji fayli olinmadi")
            abort(404)

    @app.get("/poster/<code>")
    def poster(code):
        m = sv.get_movie_by_code(code)
        if not m or not m["poster_file_id"]:
            abort(404)
        try:
            data, ctype = fetch_poster(m["poster_file_id"])
        except Exception:
            abort(404)
        return Response(data, mimetype=ctype, headers={"Cache-Control": "public, max-age=3600"})

    @app.errorhandler(404)
    def not_found(e):
        if request.path.startswith("/api/"):
            return jsonify({"error": "not found"}), 404
        return render_template("index.html", items=[], q="", kind=None, bot=cfg.bot_username, missing=True), 404

    return app


def boot_background(app):
    """Haqiqiy ishga tushishda: webhook va davriy ishlar (testlarda chaqirilmaydi)."""
    if not cfg.problems():
        threading.Thread(target=register_webhook, daemon=True).start()
        if cfg.scheduler:
            scheduler.start(handlers.send_reminder)


app = create_app()
if __name__ != "__main__":
    import os
    if not os.environ.get("TILAKINO_NO_BOOT"):
        boot_background(app)

if __name__ == "__main__":
    import os
    boot_background(app)
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
