from datetime import datetime, timedelta, timezone
import logging
import re
from typing import Dict
from dotenv import load_dotenv
from langchain_core.runnables import RunnableLambda

from langchain_core.prompts import ChatPromptTemplate
from langchain_core.runnables import RunnablePassthrough
from langchain_core.output_parsers import StrOutputParser

from src.core.chroma_database import ChromaDatabase

from config import chroma_configuration
from src.constants import NUMERIC_TIME_PATTERNS, TIME_EXPRESSIONS
from src.core.translator import GoogleTranslator, TranslationError
from src.utils.llm import build_chat_model
from src.utils.prompts import Prompts


logger = logging.getLogger("chroma_rag")
logger.setLevel(logging.INFO)


class ChromaRAG:
    TIME_WINDOW = (-4, 0)

    def __init__(self):
        self.llm = build_chat_model("ask_hub")
        self.chroma_db = ChromaDatabase(collection_name=chroma_configuration["collection_name"])
        self.translator = GoogleTranslator()

    @classmethod
    def get_query_time_window_filter(cls, text: str) -> Dict:
        results = []
        text_lower = text.lower()

        # Search for exact matches from dictionary
        for expression, days_offset in TIME_EXPRESSIONS.items():
            pattern = r"\b" + re.escape(expression) + r"\b"
            matches = re.finditer(pattern, text_lower)
            for match in matches:
                results.append(days_offset)

        # Search for numeric patterns
        for pattern, offset_func in NUMERIC_TIME_PATTERNS.items():
            matches = re.finditer(pattern, text_lower)
            for match in matches:
                number = match.group(1)
                days_offset = offset_func(number)
                results.append(days_offset)

        time_window = results[0] if results else cls.TIME_WINDOW
        today = datetime.now(timezone.utc).replace(hour=23, minute=55, second=0, microsecond=0)

        start = today + timedelta(days=time_window[0])
        start_iso = start.isoformat().replace("+00:00", ".000000")
        start_ts = datetime.fromisoformat(start_iso).timestamp()

        end = today + timedelta(days=time_window[1])
        end_iso = end.isoformat().replace("+00:00", ".000000")
        end_ts = datetime.fromisoformat(end_iso).timestamp()

        time_window_filter = {
            "$and": [
                {"timestamp": {"$gte": start_ts}},
                {"timestamp": {"$lte": end_ts}},
            ]
        }

        return time_window_filter

    def run_llm_with_context(self, inputs):
        question = inputs["question"]
        context = inputs["context"]
        context_docs = (
            "\n\n".join([f"- {doc['document']}" for doc in context])
            if context
            else "No relevant documents found."
        )

        prompt = ChatPromptTemplate.from_template(Prompts.RAG_TEMPLATE)

        llm_response = (prompt | self.llm | StrOutputParser()).invoke(
            {"context": context_docs, "question": question}
        )

        return {"answer": llm_response, "context": context}

    def run(self, input_question: str):
        """
        Answer a question, in the language it was asked where possible.

        The translation endpoint is a free one with a per-IP quota that an
        ingestion run can exhaust, and it used to take AskHub down with it: the
        language detection on the first line raised and the caller got a 500,
        with no answer at all. Translation is now best effort at every step. A
        throttled endpoint costs the round trip through English, which the
        retrieval and the model both tolerate, rather than the answer.
        """
        source_lang, translated_question = self._to_english(input_question)

        time_window_filter = self.get_query_time_window_filter(translated_question)

        chain = {
            "context": RunnableLambda(
                lambda q: self.chroma_db.search(q, chroma_filter=time_window_filter)
            ),
            "question": RunnablePassthrough(),
        } | RunnableLambda(self.run_llm_with_context)

        result = chain.invoke(translated_question)
        result["answer"] = self._to_source_language(result["answer"], source_lang)

        return result

    def _to_english(self, question: str) -> tuple:
        """
        The question in English, and the language to answer in.

        Falls back to querying in the original language: the embedding model is
        multilingual, so an untranslated question still retrieves, and the
        prompt still gets asked. A degraded search beats a 500.
        """
        try:
            source_lang = self.translator.detect_language(question)
        except TranslationError as error:
            logger.warning(f"Could not detect the question's language ({error}); assuming English")
            return "en", question

        if source_lang == "en":
            return source_lang, question

        self.translator.source_lang = source_lang
        try:
            return source_lang, self.translator.translate(question, target_lang="en")
        except TranslationError as error:
            logger.warning(f"Could not translate the question ({error}); querying as asked")
            return source_lang, question

    def _to_source_language(self, answer: str, source_lang: str) -> str:
        """
        The answer in the language the question was asked in, if it can be had.

        An English answer to a Catalan question is a worse answer, but it is
        still an answer, and the model is perfectly capable of being understood.
        """
        if source_lang == "en" or not answer:
            return answer

        self.translator.source_lang = "en"
        try:
            return self.translator.translate(answer, target_lang=source_lang)
        except TranslationError as error:
            logger.warning(f"Could not translate the answer ({error}); returning it in English")
            return answer


if __name__ == "__main__":
    load_dotenv()
    rag = ChromaRAG()
    # answer = rag_pipeline.invoke("What has happened today regarding the BBVA OPA?")
    result = rag.run("Que ha passat avui amb Pfizer?")
    print(result["answer"])
