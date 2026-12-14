import re
from typing import Any

_GEORGIAN_SCORE = re.compile(r"პროცენტ|ქულ|%")
_GEORGIAN_MATCH = re.compile(r"თავსებადობ|ვეწყობ|შევეწყობ|ვუხდები")
_ENGLISH_SCORE = re.compile(r"percent|score|rating|%")
_ENGLISH_MATCH = re.compile(r"compatib\w* (?:am i|are we|with (?:me|him|her|them))|our compatibility")


def _has_authoritative_relationship_score(user_context: Any | None) -> bool:
    if not user_context:
        return False
    custom = getattr(user_context, "custom_attributes", None) if not isinstance(user_context, dict) else user_context.get("custom_attributes")
    if not isinstance(custom, dict):
        return False
    rel = custom.get("relationship_context")
    return isinstance(rel, dict) and isinstance(rel.get("overall_score"), (int, float))


def comparison_score_reply(question: str, user_context: Any | None = None) -> str | None:
    """Block invented score guesses unless server-computed relationship_context is present."""
    if _has_authoritative_relationship_score(user_context):
        return None
    text = question.casefold()
    if _GEORGIAN_SCORE.search(text) and _GEORGIAN_MATCH.search(text):
        return (
            "ჩატში თავსებადობის ზუსტ რიცხვს ვერ დაგისახელებ. "
            "თუ შედარებისთვის საჭირო მონაცემები გაქვთ, გამოთვლილი შედეგი შედარების გვერდზე გამოჩნდება. "
            "აქ კი შეგვიძლია თქვენს კომუნიკაციაზე ვისაუბროთ."
        )
    if _ENGLISH_SCORE.search(text) and _ENGLISH_MATCH.search(text):
        return (
            "I can’t give an exact compatibility score in chat. "
            "If the required data is available, Compare shows the calculated result. "
            "Here we can talk about how you communicate with each other."
        )
    return None
