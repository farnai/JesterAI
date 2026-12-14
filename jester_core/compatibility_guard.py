import re

_GEORGIAN_SCORE = re.compile(r"პროცენტ|ქულ|%")
_GEORGIAN_MATCH = re.compile(r"თავსებადობ|ვეწყობ|შევეწყობ|ვუხდები")
_ENGLISH_SCORE = re.compile(r"percent|score|rating|%")
_ENGLISH_MATCH = re.compile(r"compatib\w* (?:am i|are we|with (?:me|him|her|them))|our compatibility")


def comparison_score_reply(question: str) -> str | None:
    """AI chat has no authoritative numeric score field. Keep scores in Compare."""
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
