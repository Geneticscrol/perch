# PERCH companion

Web Serial census viewer and offline JSONL replay dashboard for Shrike-Fi (`schema: 1`). Passive by default; when connected to firmware compiled with `PERCH_TX_ENABLE=1` (`hello.tx_capable: true`), an opt-in gated TX panel appears for explicit arming and bounded test bursts.

- **Live Web Serial:** Requires Chrome or Edge over HTTPS or `http://localhost` (115200 baud).
- **Offline Demo & Replay:** **Demo** (`./demo.jsonl`) and **Load `.jsonl`** work in any browser without Web Serial hardware.

**GitHub Pages:** [geneticscrol.github.io/perch/companion/](https://geneticscrol.github.io/perch/companion/) after the Pages workflow has run once. If the link 404s, open the repo **Settings → Pages** and set the source to **GitHub Actions**.

Local:

```bash
cd companion
python -m http.server 8080
```

Open `http://localhost:8080`, click **Demo** to replay the bundled capture, or click **Connect** and pick the Shrike-Fi port at 115200.
