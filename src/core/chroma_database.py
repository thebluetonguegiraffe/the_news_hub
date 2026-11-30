import os
from typing import Dict, List
from dotenv import load_dotenv

import voyageai
from chromadb import Documents, EmbeddingFunction, HttpClient, Embeddings, CloudClient

from src.models.chroma_models import ChromaDoc
from src.utils.rate_limit import embeddings_limiter
from config import chroma_configuration, embeddings_configuration

# Stamped on every document as it is embedded. A collection that does not record
# which model produced its vectors is how a change of provider becomes invisible:
# the numbers keep their shape and the queries keep returning rows, they just
# stop meaning anything. One field per document makes that answerable by looking.
EMBEDDING_MODEL_KEY = "embedding_model"

# Characters per token, used only to size a batch before sending it. The real
# count comes back in the response; this just has to be close enough to keep a
# request inside the per-minute token allowance, so it errs on the small side.
CHARS_PER_TOKEN = 3.5


def estimate_tokens(text: str) -> int:
    """A cheap upper-ish estimate of what a text will cost to embed."""
    return max(1, int(len(text or "") / CHARS_PER_TOKEN))


def batch_by_tokens(texts: List[str], max_tokens: int) -> List[List[str]]:
    """
    Split texts into batches no single one of which blows the token allowance.

    A text that is over the allowance on its own still goes out alone: the
    provider truncates it at the model's context length, which is the same
    outcome as before and better than dropping the document.
    """
    batches: List[List[str]] = []
    current: List[str] = []
    current_tokens = 0
    for text in texts:
        tokens = estimate_tokens(text)
        if current and current_tokens + tokens > max_tokens:
            batches.append(current)
            current, current_tokens = [], 0
        current.append(text)
        current_tokens += tokens
    if current:
        batches.append(current)
    return batches


class CustomEmbedder(EmbeddingFunction):
    """
    Embed text with Voyage.

    Voyage is asymmetric: it prefixes a document and a query differently, and a
    query embedded as a document retrieves worse. `input_type` picks the side.
    The default embeds documents, which is what the collection stores and what
    the category prototypes are compared against; `ChromaDatabase` keeps a
    second instance for the query side.
    """

    def __init__(self, input_type: str = "document"):
        self.client = voyageai.Client(
            api_key=os.getenv("VOYAGE_API_KEY"),
            base_url=embeddings_configuration["endpoint"],
            # Transient network failures only. A 429 is left to the limiter,
            # which paces the next call instead of hammering the same one.
            max_retries=2,
        )
        self.model = embeddings_configuration["model"]
        self.dimensions = embeddings_configuration["dimensions"]
        self.input_type = input_type

    def __call__(self, texts: Documents) -> Embeddings:
        if isinstance(texts, str):
            texts = [texts]

        texts = list(texts)
        if not texts:
            return []

        embeddings: List[List[float]] = []
        for batch in batch_by_tokens(texts, embeddings_configuration["max_batch_tokens"]):
            tokens = sum(estimate_tokens(text) for text in batch)
            response = embeddings_limiter.call(
                lambda batch=batch: self.client.embed(
                    batch,
                    model=self.model,
                    input_type=self.input_type,
                    output_dimension=self.dimensions,
                ),
                description=f"{len(batch)} {self.input_type} embeddings",
                tokens=tokens,
            )
            embeddings.extend(list(vector) for vector in response.embeddings)
        return embeddings


class ChromaDatabase:
    def __init__(self, collection_name: str):
        if chroma_configuration.get("host") == "localhost":
            self.client = HttpClient(
                host=chroma_configuration["host"], port=chroma_configuration["port"]
            )
        else:
            self.client = CloudClient(
                tenant='9afc23b2-89c9-463c-b136-cf99ce4b7853',
                database=chroma_configuration["database"],
                api_key=os.getenv("CHROMA_DB_TOKEN"),
            )

        self.embedder = CustomEmbedder(input_type="document")
        # Queries are embedded on the query side of the model, so they cannot go
        # through the collection's own embedding function.
        self.query_embedder = CustomEmbedder(input_type="query")
        self.collection = self.client.get_or_create_collection(
            name=collection_name, embedding_function=self.embedder
        )

    def get_collection(self):
        return self.collection

    def _stamped(self, metadata: Dict) -> Dict:
        """Record which model produced the vector stored beside this metadata."""
        return {**metadata, EMBEDDING_MODEL_KEY: self.embedder.model}

    def add_documents(self, documents: List[ChromaDoc]):
        self.collection.add(
            documents=[d.document for d in documents],
            ids=[str(d.id) for d in documents],
            metadatas=[self._stamped(d.metadata.to_dict()) for d in documents],
        )

    def add_document(self, d: ChromaDoc):
        self.collection.add(
            documents=d.document,
            ids=str(d.id),
            metadatas=self._stamped(d.metadata.to_dict()),
        )

    def update_documents(self, documents: Dict):
        self.collection.update(
            ids=documents["ids"],
            metadatas=documents["metadatas"],
        )

    def search(self, query: str, top_k: int = 5, chroma_filter: Dict = None) -> List[Dict]:
        query_results = self.collection.query(
            # Embedded here rather than passed as `query_texts`, so the query
            # goes through the query side of the embedding model.
            query_embeddings=self.query_embedder([query]),
            n_results=top_k,
            where=chroma_filter,
        )
        results = []
        for _id, doc, metadata in zip(
            query_results["ids"][0], query_results["documents"][0], query_results["metadatas"][0]
        ):
            doc = {"id": _id, "document": doc, "metadata": metadata}
            results.append(doc)
        return results

    def search_with_filter(
        self,
        chroma_filter: Dict,
        limit: int = None,
        include: List = ["documents", "metadatas"],
        offset: int = 0,
    ) -> List[Dict]:
        if chroma_filter and any(chroma_filter.values()):
            result = self.collection.get(
                where=chroma_filter, limit=limit, include=include, offset=offset
            )
        else:
            result = self.collection.get(limit=limit, include=include, offset=offset)
        return result

    def list_collections(self) -> list:
        try:
            collections = self.client.list_collections()
            return [col.name for col in collections]
        except Exception as e:
            print(f"Failed to list collections: {e}")
            return []

    def delete_collection(self, collection_name: str):
        """Delete the current collection from the Chroma database."""
        try:
            self.client.delete_collection(name=collection_name)
            print(f"Collection '{collection_name}' deleted successfully.")
        except Exception as e:
            print(f"Failed to delete collection '{collection_name}': {e}")


if __name__ == "__main__":
    load_dotenv()
    db = ChromaDatabase(collection_name=chroma_configuration["collection_name"])
    print(db.list_collections())
    # db.delete_collection(collection_name="news")  # Deletes the collection
