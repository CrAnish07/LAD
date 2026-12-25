"""Text preparation helpers shared by historical ingestion and retrieval-augmented analysis."""
import textwrap

def chunk_text(text, chunk_size=500, overlap=50):
    """
    Break text into overlapping chunks for embedding.
    Useful when documents/logs are too long to embed as a whole.
    """
    chunks = []
    start = 0
    # Chunks are cut by character count, so a log line may be split in two.
    # overlap must be smaller than chunk_size, or start never moves forward.
    while start < len(text):
        end = start + chunk_size
        chunks.append(text[start:end])
        # Step back so text at a boundary also appears in the next chunk.
        start = end - overlap
    return chunks

def build_context(results, k=3):
    """
    Format retrieved results into a readable context string that will be passed into the LLM.
    """
    ctx_parts = []
    for i, (doc, score) in enumerate(results, start=1):
        # Flatten and truncate each match to keep the LLM prompt compact.
        snippet = doc.page_content.strip().replace("\n", " ")
        ctx_parts.append(f"[{i}] (score {score:.4f}) {snippet[:500]}")
    return "\n".join(ctx_parts)
