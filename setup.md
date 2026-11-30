# Project Setup Guide

## Model providers

---

The pipeline talks to two providers, both on their free tier, and each needs a
key in the environment (and as an Airflow Variable of the same name, which the
DAGs read):

| Variable | Used by | Where to get it |
| --- | --- | --- |
| `VOYAGE_API_KEY` | every embedding: ingestion, enrichment and AskHub's query side | https://dashboard.voyageai.com/ |
| `GEMINI_API_KEY` | trend labels, category descriptions, AskHub's answer | https://aistudio.google.com/apikey |

Ingestion only embeds, so the two ingestion DAGs are given the Voyage key
alone; enrichment is the one DAG that needs both.

Before trusting a change of model or key, run the pre-flight. It lists the
catalogue, labels a sample cluster under the real token budget and embeds a
couple of texts, which is enough to catch a model name that no longer exists, a
key that is not valid, and a reasoning budget that leaves no room for an answer:

```bash
python scripts/check_providers.py
```

Both free tiers throttle hard, and the limits are stated in `config.py` rather
than scattered through the code. Two of them are worth knowing about:

* A Voyage account with no payment method is capped at **3 requests and 10K
  tokens per minute**. Adding a payment method raises that to 2000 RPM and 16M
  TPM *without* making the first 200M tokens any less free; the only thing to
  change afterwards is `requests_per_minute` and `tokens_per_minute` in
  `embeddings_configuration`.
* Gemini's free tier has a per-day cap as well as a per-minute one. The code
  tells them apart: a per-minute throttle is retried, a spent daily quota stops
  the run on the spot, since nothing clears it before midnight Pacific. The
  categories are written before any model call, so a run cut short that way
  still leaves every document categorised, only without trend labels.

### Changing embedding model

Vectors from two different models are not comparable: searching a collection
that holds both returns noise, and nothing in the query path can detect it. So
a change of embedding model means either re-embedding every stored document or
starting a new collection, never mixing the two.

This project starts a new collection, named after the model, and leaves the
previous one in place rather than deleting or rewriting it. The cost is the
history: the new collection begins empty and the API serves only what has been
ingested since, so the first runs have to be triggered by hand before there is
anything to search. Re-running the ingestion DAGs for the buckets you want
populates it.

Every document is stamped with the model that embedded it, so which model a
vector came from is answerable by looking at the document rather than inferred
from the collection's name.

The category threshold has to be re-derived in the same breath, because it is a
property of the model's similarity scale and not of the taxonomy. Skipping this
step leaves the classification silently assigning everything to `general`,
which is what the 0.55 tuned for `mistral-embed` did under `voyage-4-lite`:

```bash
python scripts/one_off/calibrate_category_threshold.py --date <bucket>
```

## Airflow Setup

---

The **Airflow service** (scheduler, workers, and UI) is containerized and can be deployed via this [repository](https://github.com/thebluetonguegiraffe/dockerized_airflow). The project’s DAGs are located in the `airflow_dags` folder and are integrated into the environment by mounting that directory as a  **Docker volume** .

```bash
>> dockerized_airflow/airflow.yaml
- ${HOME}/the_news_hub/airflow_dags:/opt/airflow/dags/the_news_hub
```

To execute the code defined in the DAGs, the environment requires specific system dependencies. Consequently, the project is **dockerized** and pushed to  **GitHub Container Registry (GHCR)**. When Airflow triggers a DAG, it builds a container with all necessary dependencies to execute the script in an isolated, consistent environment.

To create The News Hub docker image and push it into GHCR:

```bash
make cr-login
make build-no-cache
make push
```

Notice that to authenticate with the **GitHub Container Registry (GHCR)** and push or pull your Docker images, you need a  **Personal Access Token (PAT)**.

Additionally, note that to update a DAG file and have the changes reflected in Airflow, you must do one of the following:
- Make the changes locally, commit them to GitHub, and then pull them on the VPS where the Airflow container is running (so the volume gets updated).
- Make the changes directly on the DAG file in the VPS, which updates the volume and allows you to test the changes before committing them.

## API deploy

---

The **News Hub API** is containerized for portability and exposed securely via a  **Cloudflare Tunnel** , which eliminates the need to open firewall ports on your server.

```bash
make deploy api
```

Tunnel can be set up by adding this to the tunnel `config.json`

```bash
>> cat /etc/cloudflared/tunnels-config.yml
tunnel: tunnel-id
credentials-file: /etc/cloudflared/tunnel-id.json
ingress:
  - hostname: the-news-hub-api.thebluetonguegiraffe.online
    service: http://localhost:7010
```


## Dashboard Deploy

---

Dashboard deploy is perfomed via Vercel.
