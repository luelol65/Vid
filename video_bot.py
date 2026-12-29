"""Erstellt ein Kurzvideo (9:16) und postet es über Buffer auf TikTok, Instagram und YouTube."""
import asyncio, base64, datetime, json, os, random, subprocess, sys, tempfile
from pathlib import Path
import requests

TOPICS = ["Random Facts", "Fitness", "Autos"]
LANGUAGE = os.getenv("VIDEO_LANGUAGE", "Deutsch")
VOICE = os.getenv("VOICE", "de-DE-ConradNeural")
MODEL = os.getenv("GEMINI_MODEL") or "gemini-3.8-flash"
DRY_RUN = os.getenv("DRY_RUN", "true").lower() != "false"
HISTORY = Path("history.json")
OUT = Path("output")

def env(name):
    value = os.getenv(name)
    if not value:
        sys.exit(f"Fehlt: {name} (in GitHub unter Settings > Secrets eintragen)")
    return value

def check(r):
    if not r.ok:
        sys.exit(f"Fehler {r.status_code} bei {r.url.split('?')[0]}: {r.text[:500]}")
    return r

def write_script(topic, old_titles):
    prompt = f"""Schreibe ein Skript für ein Kurzvideo (25-40 Sekunden) auf {LANGUAGE}.
Thema: {topic}. Erster Satz ist ein starker Hook. Nur gut belegte, unstrittige Fakten,
keine erfundenen Zahlen, keine Heil- oder Abnehmversprechen.
Nicht wiederholen: {old_titles[-60:]}
Antworte als JSON: {{"title": "max 80 Zeichen", "caption": "kurzer Text mit 4 Hashtags",
"scenes": [{{"text": "ein kurzer Satz", "search": "2-3 englische Suchwörter für Stockvideo"}}]}}
6 bis 8 Szenen."""
    r = check(requests.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent",
        headers={"x-goog-api-key": env("GEMINI_API_KEY")},
        json={"contents": [{"parts": [{"text": prompt}]}],
              "generationConfig": {"responseMimeType": "application/json"}}, timeout=120))
    return json.loads(r.json()["candidates"][0]["content"]["parts"][0]["text"])

def speak(text, path):
    import edge_tts
    asyncio.run(edge_tts.Communicate(text, VOICE, rate="+8%").save(str(path)))

def fetch_clip(query, path, used):
    for q in (query, query.split()[0], "abstract background"):
        r = check(requests.get("https://api.pexels.com/videos/search",
            headers={"Authorization": env("PEXELS_API_KEY")},
            params={"query": q, "orientation": "portrait", "per_page": 15}, timeout=60))
        videos = [v for v in r.json()["videos"] if v["id"] not in used]
        random.shuffle(videos)
        for v in videos:
            files = [f for f in v["video_files"] if f.get("height") and f["height"] >= 1280
                     and f["file_type"] == "video/mp4"]
            if files:
                best = min(files, key=lambda f: f["height"])
                path.write_bytes(check(requests.get(best["link"], timeout=300)).content)
                used.add(v["id"])
                return
    sys.exit(f"Kein Stockclip gefunden für: {query}")

def run(*args):
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *map(str, args)], check=True)

def duration(path):
    return float(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries",
        "format=duration", "-of", "csv=p=0", str(path)]))

def wrap(text, width=20):
    lines, line = [], ""
    for word in text.split():
        if line and len(line) + len(word) + 1 > width:
            lines.append(line); line = word
        else:
            line = f"{line} {word}".strip()
    return "\n".join(lines + [line])

def render_scene(clip, audio, text, out, tmp):
    caption = tmp / f"{out.stem}.txt"
    caption.write_text(wrap(text), encoding="utf-8")
    vf = ("scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,setsar=1,fps=30,"
          f"drawtext=fontfile=/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf:textfile={caption}:"
          "expansion=none:fontsize=64:fontcolor=white:borderw=6:bordercolor=black:line_spacing=14:"
          "x=(w-text_w)/2:y=h*0.62")
    run("-stream_loop", "-1", "-i", clip, "-i", audio, "-t", f"{duration(audio) + 0.15:.2f}",
        "-map", "0:v", "-map", "1:a", "-vf", vf, "-af", "apad", "-c:v", "libx264", "-preset", "veryfast",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-ar", "44100", "-ac", "2", out)

def build(script, tmp):
    used, parts = set(), []
    for i, scene in enumerate(script["scenes"]):
        clip, audio, part = tmp / f"c{i}.mp4", tmp / f"a{i}.mp3", tmp / f"s{i}.mp4"
        speak(scene["text"], audio)
        fetch_clip(scene["search"], clip, used)
        render_scene(clip, audio, scene["text"], part, tmp)
        parts.append(part)
    listing = tmp / "list.txt"
    listing.write_text("".join(f"file '{p}'\n" for p in parts))
    OUT.mkdir(exist_ok=True)
    final = OUT / "video.mp4"
    run("-f", "concat", "-safe", "0", "-i", listing, "-c", "copy", "-movflags", "+faststart", final)
    return final

def buffer_api(query, variables=None):
    r = check(requests.post("https://api.buffer.com",
        headers={"Authorization": f"Bearer {env('BUFFER_API_KEY')}"},
        json={"query": query, "variables": variables or {}}, timeout=120))
    body = r.json()
    if body.get("errors"):
        sys.exit(f"Buffer-Fehler: {body['errors']}")
    return body["data"]

def upload(video, org):
    b64 = lambda s: base64.b64encode(s.encode()).decode()
    data = video.read_bytes()
    r = check(requests.post("https://uploads.buffer.com/uploads", data=data, timeout=600, headers={
        "Authorization": f"Bearer {env('BUFFER_API_KEY')}", "Tus-Resumable": "1.0.0",
        "Content-Type": "application/offset+octet-stream", "Upload-Length": str(len(data)),
        "Upload-Metadata": f"filename {b64(video.name)},organizationId {b64(org)}"}))
    return r.json()["id"]

def publish(video, script):
    org = buffer_api("query { account { organizations { id } } }")["account"]["organizations"][0]["id"]
    channels = buffer_api("query($input: ChannelsInput!) { channels(input: $input) { id service } }",
                          {"input": {"organizationId": org}})["channels"]
    channels = [c for c in channels if c["service"] in ("tiktok", "instagram", "youtube")]
    if not channels:
        sys.exit("Keine TikTok-, Instagram- oder YouTube-Kanäle in Buffer verbunden.")
    asset = upload(video, org)
    failed = []
    for c in channels:
        post = {"channelId": c["id"], "text": script["caption"], "schedulingType": "automatic",
                "mode": "shareNow", "assets": [{"video": {"id": asset}}]}
        if c["service"] == "instagram":
            post["metadata"] = {"instagram": {"type": "reel", "shouldShareToFeed": True}}
        if c["service"] == "youtube":
            post["metadata"] = {"youtube": {"title": script["title"][:95], "categoryId": "27",
                                            "madeForKids": False}}
        try:
            result = buffer_api("""mutation($input: CreatePostInput!) { createPost(input: $input) {
                __typename ... on PostActionSuccess { post { id } } ... on MutationError { message } } }""",
                {"input": post})["createPost"]
            if result["__typename"] != "PostActionSuccess":
                failed.append(f"{c['service']}: {result.get('message')}")
            else:
                print("An Buffer übergeben:", c["service"])
        except SystemExit as e:
            failed.append(f"{c['service']}: {e}")
    return failed, len(channels)

def main():
    history = json.loads(HISTORY.read_text()) if HISTORY.exists() else []
    topic = TOPICS[datetime.date.today().toordinal() % len(TOPICS)]
    script = write_script(topic, [h["title"] for h in history])
    print(json.dumps(script, ensure_ascii=False, indent=2))
    with tempfile.TemporaryDirectory() as tmp:
        video = build(script, Path(tmp))
    if DRY_RUN:
        print(f"Testlauf: Video liegt in {video}, nichts wurde gepostet.")
        return
    failed, total = publish(video, script)
    if len(failed) < total:
        history.append({"date": str(datetime.date.today()), "title": script["title"]})
        HISTORY.write_text(json.dumps(history, ensure_ascii=False, indent=1))
    if failed:
        sys.exit("Nicht gepostet: " + "; ".join(failed))

if __name__ == "__main__":
    main()
