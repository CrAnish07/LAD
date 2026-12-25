"""Load historical log files, split them into chunks, and store their embeddings in Qdrant."""
# ingest_apache.py
from pathlib import Path
import argparse
import re
import time
import uuid
from client import qdrant_client, create_collection
from vectorstore import get_vectorstore
from text_utils import chunk_text

DEFAULT_LOG_FILE = Path(__file__).resolve().parent.parent / "data" / "sample_logs" / "Apache_2k.log"
# Sending small batches with a pause between them helps stay within the
# embedding API's rate limits.
EMBEDDING_BATCH_SIZE = 50
EMBEDDING_BATCH_INTERVAL_SECONDS = 31
MAX_RATE_LIMIT_ATTEMPTS = 5


def _is_rate_limit_error(error):
    """Return whether an embedding error indicates a provider rate limit."""
    # Match on the error text rather than on a specific SDK exception class.
    message = str(error).lower()
    return any(marker in message for marker in ("429", "resource_exhausted", "quota exceeded", "rate limit"))


def _retry_delay(error, attempt):
    """Calculate a retry wait, preferring any delay supplied by the provider."""
    match = re.search(r"retry in ([0-9]+(?:\.[0-9]+)?)s", str(error), re.IGNORECASE)
    # Add a small margin so the retry does not arrive slightly too early.
    if match:
        return float(match.group(1)) + 2
    # No delay suggested: back off 30s, 60s, 120s... capped at 5 minutes.
    return min(30 * (2 ** (attempt - 1)), 300)


def ingest_logs(file_path=DEFAULT_LOG_FILE, collection_name=None):
    """Embed a historical log file and store its chunks with stable IDs."""
    client = qdrant_client()
    collection_name = create_collection(client, collection_name)
    vector_store = get_vectorstore(client, collection_name)

    with open(file_path, "r", encoding="utf-8") as f:
        raw_logs = f.read()

    # Overlap preserves some context between neighbouring chunks.
    chunks = chunk_text(raw_logs, chunk_size=500, overlap=50)

    texts = [chunk.strip() for chunk in chunks if chunk.strip()]
    source = str(Path(file_path).resolve())
    # "historical" is the tag main.py filters on when retrieving related logs.
    metadata = [{"source": "historical", "file": source} for _ in texts]
    # Stable IDs make reruns after a quota/network failure idempotent: chunks
    # already written are updated in place instead of duplicated.
    ids = [
        str(uuid.uuid5(uuid.NAMESPACE_URL, f"{source}:{index}"))
        for index in range(len(texts))
    ]

    completed = 0
    last_batch_at = None
    for offset in range(0, len(texts), EMBEDDING_BATCH_SIZE):
        batch_texts = texts[offset:offset + EMBEDDING_BATCH_SIZE]
        batch_metadata = metadata[offset:offset + EMBEDDING_BATCH_SIZE]
        batch_ids = ids[offset:offset + EMBEDDING_BATCH_SIZE]

        # Only wait for the rest of the interval; time already spent counts toward it.
        if last_batch_at is not None:
            elapsed = time.monotonic() - last_batch_at
            wait = EMBEDDING_BATCH_INTERVAL_SECONDS - elapsed
            if wait > 0:
                print(f"Rate-limit pacing: waiting {wait:.0f}s before the next embedding batch.", flush=True)
                time.sleep(wait)

        # Retry only rate-limit failures. Other errors, or running out of attempts,
        # stop the run. The stable IDs above make it safe to run again.
        for attempt in range(1, MAX_RATE_LIMIT_ATTEMPTS + 1):
            try:
                vector_store.add_texts(
                    batch_texts,
                    metadatas=batch_metadata,
                    ids=batch_ids,
                    batch_size=EMBEDDING_BATCH_SIZE,
                )
                last_batch_at = time.monotonic()
                completed += len(batch_texts)
                print(f"Embedded {completed}/{len(texts)} historical chunks.", flush=True)
                break
            except Exception as exc:
                if not _is_rate_limit_error(exc) or attempt == MAX_RATE_LIMIT_ATTEMPTS:
                    raise
                wait = _retry_delay(exc, attempt)
                print(
                    f"Gemini embedding rate limit reached; retrying batch in {wait:.0f}s "
                    f"(attempt {attempt + 1}/{MAX_RATE_LIMIT_ATTEMPTS}).",
                    flush=True,
                )
                time.sleep(wait)

    print(f"Ingested {len(texts)} log chunks into collection '{collection_name}'")

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Ingest a historical log file into Qdrant.")
    parser.add_argument(
        "file_path",
        nargs="?",
        help="log file to ingest (defaults to the repository sample, or the Docker-mounted sample)",
    )
    args = parser.parse_args()
    file_path = Path(args.file_path) if args.file_path else DEFAULT_LOG_FILE
    # In the Docker image the repository sample is absent, so when no path was
    # given, try the locations where logs are mounted.
    docker_inputs = (
        Path("/var/log/lad/lad.log"),
        Path("/var/log/lad/Apache_2k.log"),
    )
    if not file_path.is_file() and not args.file_path:
        file_path = next((path for path in docker_inputs if path.is_file()), file_path)
    ingest_logs(file_path)
