
def matches_keywords(text, keywords):
    if not text or not keywords:
        return False

    text = text.casefold()

    return any(
        keyword.strip().casefold() in text
        for keyword in keywords
        if keyword.strip()
    )
