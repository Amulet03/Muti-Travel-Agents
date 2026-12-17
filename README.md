# MultiTravel

MultiTravel turns Chinese travel notes and user preferences into a day-by-day itinerary. Users can revise a draft, review unresolved constraints and confirm a new version. A deterministic scheduler handles times and transfers. With a live model, a Planner proposes changes and a Critic reviews the resulting schedule.

[Architecture](docs/architecture.md) · [Evaluation and metrics](docs/evaluation.md) · [MIT license](LICENSE)

## Run the offline checks

Use Python 3.11 and a platform supported by PaddlePaddle. Run these commands from the repository root in a Bash shell. The scripts load prompts and demo inputs directly from the checkout.

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
bash scripts/reproduce.sh fixture smoke
```

The smoke test checks 12 workflows with bundled data and rule-based planning. It needs no API credentials. It prints the final state of each workflow and exits with a nonzero status on a failed check. A blocked edit can be the expected outcome when the request breaks a constraint.

For the 72-case benchmark, baseline comparisons and Planner–Critic ablations, follow the [live evaluation instructions](docs/evaluation.md#live-evaluation). These runs require your own model and map credentials.

## Run the application locally

With Node.js 20.9 or later and npm installed, run the following from the repository root.

```bash
bash scripts/dev.sh
```

The launcher installs missing web dependencies with `npm ci`. Open [the web app](http://127.0.0.1:3000) or [the API documentation](http://127.0.0.1:8000/docs). The alternative Streamlit interface runs with `python -m streamlit run app.py --server.address 127.0.0.1`.

Start with the bundled notes. The default replay provider recognizes a fixed set of examples. Arbitrary notes or free-form model requests require a configured provider. OCR may download weights on first use. Importing external links, loading map tiles and enabling live services can send requests to third parties.

Keep the app on a trusted local machine. Local preferences, images and workflow checkpoints are stored under `data/` by default. Keep credentials in the root `.env` or shell environment. Shell variables take precedence. Never put secrets in frontend variables, logs or sample files.

## Tests

```bash
python -m pytest
(cd frontend && npm ci && npm run build)
```

The Python suite skips tests marked `live`. OCR tests need local model weights or network access for the initial download. To skip tests explicitly marked for OCR, run `python -m pytest -m "not live and not ocr"`.

## License

The project code is available under the [MIT License](LICENSE). Preserve the copyright and permission notice when redistributing it. Third-party services, models, maps and externally retrieved content are subject to their own terms.
