# AskMovies Poster Bot

Single-owner Telegram bot: when your filestore bot adds a download button to a
message in a **log channel**, this bot creates (or updates) a post in the paired
**public channel** with poster, rating and file links. One post per movie per
language; multi-audio files are added to every language post.

## Setup
```bash
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env      # fill in values
set -a; source .env; set +a
python poster_bot.py
```
Then in Telegram: `/addpair -100LOG -100PUB`, `/settings`, `/commands`.

## Run as a service
Edit paths in `posterbot.service`, then:
```bash
cp posterbot.service /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now posterbot
```

## Notes
- Keep default sequential update handling (no `concurrent_updates`).
- Settings and posts live in MongoDB (`settings`, `posts` collections).
- `migrate.py` is a one-time helper for moving from the old multi-user bot.
