"""Construct the LangChain vector-store adapter used for log similarity search."""
import os
from dotenv import load_dotenv,find_dotenv
from langchain_community.vectorstores import Qdrant
from langchain_google_genai import GoogleGenerativeAIEmbeddings
from qdrant_client import QdrantClient

load_dotenv(find_dotenv())


def get_vectorstore(client: QdrantClient, collection_name):
    """
    Initialize Qdrant vector store for similarity search.
    Uses Google Gemini embeddings for encoding queries & documents.
    """
    # Must match the model used in client.py to size the collection.
    embeddings = GoogleGenerativeAIEmbeddings(model="models/gemini-embedding-001")
    return Qdrant(
        client=client,
        collection_name=collection_name,
        embeddings=embeddings
    )
