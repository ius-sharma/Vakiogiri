# Vakiogiri: backend notes for Claude

Vakiogiri turns long YouTube videos and gaming streams into 9:16 Shorts (FastAPI backend in this folder, Next.js frontend in `frontend/`, deployed separately on Vercel).

## Where things run
- Live backend: AWS EC2 (Ubuntu), code at `~/Vakiogiri`, Python venv at `~/Vakiogiri/venv`.
- systemd service `vakiogiri` runs `uvicorn main:app --host 127.0.0.1 --port 8000`.
- Restart: `sudo systemctl restart vakiogiri`. Status: `systemctl status vakiogiri --no-pager`.
- Logs: `sudo journalctl -u vakiogiri -f` (moment-detection lines contain `GamingEngine`, `Smart Moment`, `Real signal anchors`).
- Deploys: pushing to `main` runs `.github/workflows/deploy-backend.yml`: `pytest tests` first, then pull, py_compile, restart, health check on `/docs`, auto-rollback.

## Pipeline map
- `main.py`: API routes, job queue, credits. `pipeline.py`: `run_pipeline()` download -> detect moments -> render.
- Moment detection:
  - `moment_detector.py` `detect_best_moments()`. AI mode first tries `gaming_moments_engine.py` on the downloaded file; if it finds no real signal anchors it falls through to the transcript pipeline (Whisper/Groq transcript, `transcript_arc_finder.py` sentence-ID arcs, `moment_critic.py`, audio surges, comments, heatmap, visual, prosody).
  - Stream / supercut mode: `stream_detector.py` (audio peaks) + `gemini_stream_detector.py`.
  - `/moments/discover`: with `MOMENT_ENGINE=v3` (env) or `"engine":"v3"` (request) it runs `moments_v3/` (audio, captions, heatmap, comments -> Groq LLMs find moments in the dialogue, loud peaks fill gaps -> Gemini watches the clips only if the key's project allows it -> final round compares the best -> top 6). Any v3 error falls back to v2 = `gemini_moments_discoverer.py` -> gaming engine with the URL only.
  - Direct generate in AI mode also uses v3 when `MOMENT_ENGINE=v3`. Each moment has `checked_by`: `video`, `dialogue` or `sound`.
  - Score engines on creator-marked moments: `venv/bin/python -m moments_v3.evaluate testset.json --engines v2,v3`.
  - Heatmap: `youtube_heatmap.py`.
- Edits: `edit_engine/` (light style, max 4 effects). `plan.py`: Groq reads the clip's script for beats and meme slots, sound/motion jumps give the exact second. `render.py`: zooms + loudness. `sfx.py`: synthesised whoosh/boom/ding/pop on the zooms (`EDIT_SFX=off` to mute). `facecam.py`: webcam overlay found by its fixed border, no AI. Turn off with `EDIT_ENGINE=off`; a failed edited render falls back to the plain one. Logs: `EditEngine`.
- Rendering and layouts: `vakiogiri_layout.py` (presets `gaming_split`, `face_top_game_bottom`). Storage: `storage.py` (Supabase).

## Rules
- Never break or remove the existing layout presets.
- Never print, commit or copy `.env`, `cookies.txt` or any key/token.
- Don't edit files directly on the server for real fixes: change the repo and push, so the server and GitHub stay in sync (the deploy uses `git merge --ff-only`).
- Owner talks in casual Hinglish; keep explanations short and practical.
