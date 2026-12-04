# TikTok LIVE Recorder → Telegram (GitHub Actions)

Monitors TikTok accounts, records their LIVE streams with FFmpeg, and uploads the recordings to a Telegram chat or
channel. Runs on GitHub-hosted runners: no VPS, no always-on PC, no paid services.

> **Use responsibly.** Only record streams you are authorized to capture (your own account, or explicit permission
> from the creator). Recording and redistributing other people's streams can violate TikTok's Terms, copyright and
> privacy law. The `record` command refuses accounts that are not listed in `config.yaml`. You are responsible for
> your use of this tool.

---

## 1. Can GitHub Actions record a long LIVE? (honest analysis)

| Constraint | Reality | Consequence |
|---|---|---|
| Job time limit | **6 h per job** (hosted runners) | A single job cannot record an unlimited stream. |
| Always-on | Runners are ephemeral; no background services | Everything must be started by a trigger and survive being killed. |
| `schedule` trigger | Minimum 5 min, **best effort** (delays of 5-30+ min happen; runs can be dropped); schedules in public repos are auto-disabled after 60 days without repo activity | Detection latency is typically 5-15 min. **You will miss the first minutes of a LIVE.** |
| Minutes | Public repo: standard runners are free. **Private repo: 2,000 free min/month** | A 5-minute cron costs ~8,600 billed min/month (each job is rounded up to 1 min) → use a **public repo**, or lengthen the cron (e.g. every 30 min ≈ 1,440 min). Recording time is extra. |
| Artifacts | 500 MB free storage (private repos), temporary | Only for *leftover* files; never the main store. |
| Disk | ~14 GB free on the runner | Segments are uploaded and deleted as they close. |
| Telegram | Bot API: **50 MB/file**. MTProto: **~2 GB/file** (4 GB Premium) | A 1 h segment (~1-1.5 GB) needs MTProto mode; in Bot API mode files are split losslessly into ≤48 MB pieces. |
| TikTok | Unofficial endpoints; datacenter IPs are sometimes blocked/captcha'd | May need `TIKTOK_PROXY`; breakage when TikTok changes its API. |
| GitHub terms | Actions is meant for software build/test/deploy workflows; using it as a general-purpose compute service may breach the Additional Product Terms | **Review GitHub's terms yourself**; heavy 24/7 use can get a repo/account flagged. |

**Conclusion:** GitHub Actions can record long LIVEs *approximately*: in chained ≤5 h 45 min slices with a gap of
roughly 1 minute at each hand-over, plus a detection delay at the start. It cannot give gap-free, instant, unlimited
capture. If you need that, use a small always-on machine instead.

## 2. Architectures compared

**A. Long-lived "daemon" job** - one workflow loops for ~5 h 50 min polling every N seconds and re-triggers itself.
+ Fast detection (seconds) + simple. − Burns ~43,000 min/month even when nobody streams (needs a public repo and
sits right at the edge of GitHub's fair-use terms), one stuck loop = no monitoring, still needs a cron safety net.

**B. Scheduled detector + on-demand recorders (chosen)** - a tiny cron job (`monitor.yml`, ~30 s) asks "who is
LIVE?" and dispatches one `record.yml` run per live account, never twice (it inspects active runs). `record.yml`
records in time slices and, if the stream is still live, dispatches *itself* to continue on a fresh runner.
+ Cheap when idle, one failure doesn't affect other accounts, state is explicit, scales per account.
− Detection delay = cron jitter, ~1 min gap per hand-over.

**Choice: B**, because idle cost is tiny and failure domains are small. Its weak point (cron jitter) is inherent to
GitHub and documented above.

## 3. How it works

```
cron */5 ─► monitor.yml ── check (yt-dlp/web API) ──► live accounts
                               │ not already recording?
                               ▼
                       record.yml (per account, concurrency group)
   ffmpeg -c copy ─► seg_00000.ts ─┐ closed segments only
   (reconnects, restarts)          ├─► remux mp4 ─► split ≤ limit ─► Telegram (retry/backoff) ─► delete
                                   └─ failure ─► work/<user>/failed ─► workflow artifact (3 days) + Telegram alert
   state branch: room_id, next part number, uploaded parts   (no duplicate announcements, continuous numbering)
   time slice used up & still LIVE ─► `gh workflow run record.yml` (hand-over)
```

Reliability features: per-account concurrency groups + active-run check (no duplicate recordings); `state` branch
keeps the stream's room id and part counter across runner slices; ffmpeg auto-reconnect and restart loop; offline
grace period (3 consecutive offline checks) before a stream counts as ended; segments uploaded *while* recording so a
dying runner loses at most the current segment; `always()` steps persist state and keep undelivered files as artifacts;
SIGINT/SIGTERM (workflow cancel) finalizes ffmpeg gracefully; secrets are redacted from logs and exceptions.

Library choice: LIVE detection uses TikTok's public web endpoints directly (no third-party code to trust), with
**yt-dlp** as fallback (widely used, actively maintained, no network side effects beyond HTTP requests). Unofficial
websocket clients such as `TikTokLive` were not used because only stream URLs are needed; they add a dependency and a
bigger attack surface. Review anything you add, and keep `yt-dlp` up to date (it breaks when TikTok changes).

## 4. Setup

1. **Create a repo** from these files. Make it **public** if you want the 5-minute cron to stay free (the account
   list in `config.yaml` is then public; you can keep it private and accept fewer polls).
2. `cp config.example.yaml config.yaml`, list the accounts you are authorized to record, commit.
3. **Telegram bot**: talk to [@BotFather](https://t.me/BotFather) → `/newbot` → copy the token. Add the bot to your
   channel as **administrator** (or message it for a private chat). Find the chat id with
   `TELEGRAM_BOT_TOKEN=... python scripts/get_chat_id.py` (channels look like `-100123...`).
4. **Secrets** (Settings → Secrets and variables → Actions):

   | Secret | Required | Purpose |
   |---|---|---|
   | `TELEGRAM_BOT_TOKEN` | yes | bot token |
   | `TELEGRAM_CHAT_ID` | yes | target chat/channel |
   | `TELEGRAM_API_ID`, `TELEGRAM_API_HASH` | mtproto mode | from https://my.telegram.org |
   | `TELEGRAM_SESSION_STRING` | optional (mtproto) | user session from `scripts/make_session.py` |
   | `TIKTOK_PROXY` | optional | `http://user:pass@host:port` if TikTok blocks GitHub IPs |
   | `TIKTOK_SESSIONID` | optional | your own TikTok session cookie for age-restricted LIVEs |

5. Settings → Actions → General → Workflow permissions: **Read and write permissions**.
6. Run **Actions → Monitor TikTok accounts → Run workflow**. From then on the cron takes over.

### Choosing the Telegram mode
* `bot_api` (default): zero extra setup, but ≤ ~48 MB per upload, so a 1 h recording arrives as dozens of parts.
* `mtproto`: files up to ~1.9 GB. Set `mode: mtproto` and add `TELEGRAM_API_ID/HASH`. With only the bot token, use a
  **public** `@channel` as chat id; MTProto bots cannot resolve private channel ids. For private channels, use a user
  `TELEGRAM_SESSION_STRING` (the session grants full account access; use a dedicated account).
  Tip: lower `segment_duration` (e.g. 1800) to stay below the size limit, since 1 h at best quality can exceed 1.9 GB.

## 5. Configuration

See `config.example.yaml`. `max_runtime` is the time one runner records before handing over (default 5 h 45 min,
hard cap 5 h 50 min). Credentials are **never** read from the YAML except the optional chat id; the
`TELEGRAM_CHAT_ID` secret takes precedence.

## 6. Testing

```bash
pip install -r requirements.txt && sudo apt-get install ffmpeg
python -m pytest -q                       # unit tests (+ real ffmpeg remux/split test)

export TELEGRAM_BOT_TOKEN=... TELEGRAM_CHAT_ID=...
python -m tiktok_recorder test-telegram   # message arrives in your chat?
python -m tiktok_recorder check -v        # prints ["name", ...] of accounts that are LIVE
python -m tiktok_recorder record --username account1   # full run locally (needs account1 to be LIVE)
python -m tiktok_recorder send --file clip.mp4 --username account1   # manual (re)delivery
```
In GitHub: run *Monitor* manually, watch the *Record* run, check the `logs-*` artifact.

## 7. Operations & troubleshooting

* **Undelivered recording**: download the `leftovers-<user>-<run>` artifact (kept 3 days), then use
  `python -m tiktok_recorder send ...`. A Telegram alert with the run link is sent automatically.
* **"Every account check failed"**: TikTok is blocking the runner IP or changed its API → set `TIKTOK_PROXY`, update
  `yt-dlp`, check the logs. The failed workflow also emails you via GitHub.
* **Cron stopped**: GitHub disables schedules after 60 days of repo inactivity (state-branch pushes count as activity
  only while streams are recorded) - re-enable or push a commit.
* A retried upload that timed out *after* Telegram accepted it can produce one duplicate; nothing is ever dropped silently.

## 8. Limitations (summary)

Detection delay of minutes; ~1 min gap per 5 h 45 min hand-over; no recording of the stream's first minutes;
unofficial TikTok endpoints may break or block datacenter IPs; Bot API mode splits files; GitHub fair-use/ToS risk
for heavy 24/7 use; MTProto bot sessions can't address private channels by id.
