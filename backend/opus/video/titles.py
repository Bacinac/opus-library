"""One reading of a film's or series' name, for every place that compares two
of them: a release name with the catalogue, a file name with TMDB."""

import re
import unicodedata


def words(title: str) -> list[str]:
    """The name's words, lower case, accents folded and an ampersand spelled
    out. Accents are folded, not dropped: dropping them made TÁR "t r", and the
    older film called Tar won on its title."""
    folded = "".join(c for c in unicodedata.normalize("NFKD", (title or "").lower())
                     if not unicodedata.combining(c))
    return re.findall(r"[^\W_]+", folded.replace("&", " and "))


def spoken(title: str) -> str:
    """The name as an indexer is asked for it. Indexers answer `Daisy Jones &
    the Six` with torrents alone; usenet posts spell the ampersand out."""
    return " ".join(title.replace("&", " and ").split())
