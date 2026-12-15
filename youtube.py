"""YouTube bağlantısı: tek seferlik yetkilendirme, belirteç yenileme, kanal bilgisi ve video yükleme.

Kullanım (sunucuda):
  docker compose exec worker python -m app.youtube auth        # tek seferlik yetkilendirme
  docker compose exec worker python -m app.youtube channel     # bağlantıyı test et
  docker compose exec worker python -m app.youtube test-upload # son kesiti ÖZEL olarak yükle
"""
import base64
import hashlib
import json
import os
import secrets
import sys
import time
import urllib.parse
from pathlib import Path

import requests

SECRETS = Path(os.environ.get("SECRETS_DIR", "/secrets"))
CLIENT_FILE = SECRETS / "client_secret.json"
TOKEN_FILE = SECRETS / "youtube_token.json"
REDIRECT = "http://localhost:8765/"
SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/yt-analytics.readonly",
]
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://www.googleapis.com/youtube/v3"
UPLOAD_API = "https://www.googleapis.com/upload/youtube/v3/videos"
_cache: dict = {}


def _client() -> dict:
    if not CLIENT_FILE.exists():
        raise RuntimeError(f"{CLIENT_FILE} bulunamadı. Google Cloud'dan indirdiğin JSON'u oraya kopyala.")
    data = json.loads(CLIENT_FILE.read_text())
    c = data.get("installed") or data.get("web")
    if not c:
        raise RuntimeError("client_secret.json beklenen biçimde değil (Desktop app türünde olmalı)")
    return c


def _save_token(tok: dict) -> None:
    SECRETS.mkdir(parents=True, exist_ok=True)
    tmp = TOKEN_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(tok))
    os.chmod(tmp, 0o600)
    tmp.replace(TOKEN_FILE)


def access_token() -> str:
    """Geçerli erişim belirteci döndürür; süresi dolmuşsa yeniler."""
    if _cache.get("exp", 0) > time.time() + 60:
        return _cache["token"]
    if not TOKEN_FILE.exists():
        raise RuntimeError("YouTube yetkilendirmesi yapılmamış: python -m app.youtube auth")
    tok = json.loads(TOKEN_FILE.read_text())
    c = _client()
    r = requests.post(TOKEN_URL, data={"client_id": c["client_id"], "client_secret": c["client_secret"],
                                       "refresh_token": tok["refresh_token"], "grant_type": "refresh_token"},
                      timeout=30)
    if r.status_code in (400, 401):
        raise RuntimeError(f"YouTube yetkisi geçersiz, yeniden yetkilendirme gerekli: {r.text[:300]}")
    r.raise_for_status()
    data = r.json()
    _cache.update(token=data["access_token"], exp=time.time() + int(data.get("expires_in", 3600)))
    return _cache["token"]


def _headers() -> dict:
    return {"Authorization": f"Bearer {access_token()}"}


def channel() -> dict:
    r = requests.get(f"{API}/channels", params={"part": "snippet,statistics,status", "mine": "true"},
                     headers=_headers(), timeout=30)
    r.raise_for_status()
    items = r.json().get("items", [])
    if not items:
        raise RuntimeError("Bu Google hesabına bağlı YouTube kanalı bulunamadı")
    ch = items[0]
    return {"id": ch["id"], "title": ch["snippet"]["title"],
            "subscribers": ch["statistics"].get("subscriberCount"),
            "videos": ch["statistics"].get("videoCount"),
            "made_for_kids_default": ch.get("status", {}).get("madeForKids")}


def upload(path: str | Path, title: str, description: str, tags: list[str] | None = None,
           privacy: str = "private", publish_at: str | None = None, category_id: str = "23") -> dict:
    """Videoyu devam ettirilebilir (resumable) yöntemle yükler. publish_at: RFC3339 (UTC), privacy=private olmalı."""
    path = Path(path)
    size = path.stat().st_size
    status = {"privacyStatus": privacy, "containsSyntheticMedia": False}
    if publish_at:
        status.update(privacyStatus="private", publishAt=publish_at)
    meta = {"snippet": {"title": title[:100], "description": description[:4900], "tags": (tags or [])[:30],
                        "categoryId": category_id, "defaultLanguage": "tr", "defaultAudioLanguage": "tr"},
            "status": status}
    init = requests.post(f"{UPLOAD_API}?uploadType=resumable&part=snippet,status", json=meta, timeout=60,
                         headers={**_headers(), "X-Upload-Content-Type": "video/mp4",
                                  "X-Upload-Content-Length": str(size)})
    if not init.ok:
        raise RuntimeError(f"Yükleme başlatılamadı HTTP {init.status_code}: {init.text[:500]}")
    location = init.headers["Location"]
    for attempt in range(5):
        try:
            with open(path, "rb") as f:
                r = requests.put(location, data=f, timeout=1800,
                                 headers={**_headers(), "Content-Type": "video/mp4", "Content-Length": str(size)})
            if r.status_code in (200, 201):
                v = r.json()
                return {"id": v["id"], "url": f"https://youtube.com/shorts/{v['id']}",
                        "privacy": v["status"]["privacyStatus"], "publish_at": v["status"].get("publishAt"),
                        "upload_status": v["status"].get("uploadStatus")}
            if r.status_code < 500:
                raise RuntimeError(f"Yükleme reddedildi HTTP {r.status_code}: {r.text[:500]}")
        except requests.RequestException:
            pass
        time.sleep(10 * (attempt + 1))
    raise RuntimeError("Yükleme 5 denemede tamamlanamadı")


# ---------- Komut satırı ----------------------------------------------------------
def _cmd_auth() -> None:
    c = _client()
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    url = AUTH_URL + "?" + urllib.parse.urlencode({
        "client_id": c["client_id"], "redirect_uri": REDIRECT, "response_type": "code",
        "scope": " ".join(SCOPES), "access_type": "offline", "prompt": "consent",
        "state": state, "code_challenge": challenge, "code_challenge_method": "S256"})
    print("\n1) Aşağıdaki bağlantıyı KENDİ bilgisayarındaki tarayıcıda aç ve kanalın Google hesabıyla izin ver:\n")
    print(url)
    print("\n2) 'Bu uygulama doğrulanmadı' uyarısında: Gelişmiş (Advanced) -> Shorts Otomasyon'a git.")
    print("3) İzin verdikten sonra tarayıcı 'bu siteye ulaşılamıyor' diyecek. NORMAL.")
    print("   Adres çubuğundaki adresin TAMAMINI (http://localhost:8765/?state=... ile başlar) kopyala.\n")
    pasted = input("4) Kopyaladığın adresi buraya yapıştır ve Enter'a bas: ").strip()
    q = urllib.parse.parse_qs(urllib.parse.urlparse(pasted).query)
    if q.get("error"):
        sys.exit(f"Google izin vermedi: {q['error'][0]}")
    if q.get("state", [""])[0] != state:
        sys.exit("Adres bu oturuma ait değil (state uyuşmuyor). Komutu baştan çalıştır.")
    code = q.get("code", [""])[0]
    if not code:
        sys.exit("Adreste 'code' bulunamadı. Adresin tamamını kopyaladığından emin ol.")
    r = requests.post(TOKEN_URL, data={"client_id": c["client_id"], "client_secret": c["client_secret"],
                                       "code": code, "code_verifier": verifier, "redirect_uri": REDIRECT,
                                       "grant_type": "authorization_code"}, timeout=30)
    if not r.ok:
        sys.exit(f"Belirteç alınamadı HTTP {r.status_code}: {r.text[:400]}")
    data = r.json()
    if "refresh_token" not in data:
        sys.exit("Google kalıcı belirteç (refresh_token) vermedi. myaccount.google.com/permissions'tan "
                 "uygulamanın erişimini kaldırıp komutu tekrar çalıştır.")
    granted = set(data.get("scope", "").split())
    missing = [s for s in SCOPES if s not in granted]
    _save_token({"refresh_token": data["refresh_token"], "scope": data.get("scope"), "created": int(time.time())})
    print("\nYETKİLENDİRME TAMAM. Belirteç güvenli şekilde kaydedildi.")
    if missing:
        print("UYARI: Şu izinler verilmedi (izin ekranında kutular işaretlenmemiş olabilir):", missing)
    _cmd_channel()


def _cmd_channel() -> None:
    ch = channel()
    print(f"Bağlı kanal: {ch['title']} (id: {ch['id']}) — abone: {ch['subscribers']}, video: {ch['videos']}, "
          f"varsayılan 'çocuklara özel': {ch['made_for_kids_default']}")


def _cmd_test_upload() -> None:
    clips = sorted(Path(os.environ.get("MEDIA_DIR", "/media"), "clips").glob("clip_*.mp4"),
                   key=lambda p: p.stat().st_mtime)
    if not clips:
        sys.exit("Yüklenecek kesit yok (/media/clips boş)")
    v = upload(clips[-1], "TEST - silinecek (otomasyon denemesi)",
               "Otomasyon sistemi bağlantı testi. Bu video özeldir ve silinecektir.", ["test"], privacy="private")
    print("ÖZEL TEST YÜKLEMESİ TAMAM:", json.dumps(v, ensure_ascii=False))
    print("YouTube Studio > İçerik bölümünde 'Özel' olarak görünmeli. Kontrol ettikten sonra silebilirsin.")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    {"auth": _cmd_auth, "channel": _cmd_channel, "test-upload": _cmd_test_upload}.get(
        cmd, lambda: sys.exit(__doc__))()
