import pytest

from opus.music.metadata.wikitext import parse_wikipedia_tracklist


@pytest.mark.parametrize("written, title", [
    ("Crawlin{{'-}}", "Crawlin'"),
    ("{{-'}}Til Death Do Us Part", "'Til Death Do Us Part"),
    ("{{-\"}}Heroes{{\"-}}", "\"Heroes\""),
    ("{{Nowrap|Any Colour You Like}}", "Any Colour You Like"),
    ("White Knuckles / Rockin' and Rollin'{{Ref|1|†}}", "White Knuckles / Rockin' and Rollin'"),
    ("Wasted Reprise{{Ref Label|Reprise|I|}}", "Wasted Reprise"),
    ("Kotton Krown{{Efn|Named \"Cotton Crown\" on the [[Compact disc|CD]] label}}", "Kotton Krown"),
    ("Slack Key Soquel Rag{{Refn|group=nb|Listed as \"Slat Key Soquel Rag\".}}", "Slack Key Soquel Rag"),
    ("\"{{Hlist|class=inline|Be My Girl\"|\"Sally}}\"", "Be My Girl / Sally"),
    ("Phases and Stages (Theme)\" / \"Walkin{{'-}}", "Phases and Stages (Theme) / Walkin'"),
    ("\"The Three Fates\" {{Plainlist|\n*a. \"Clotho\" (1:48)\n*b. \"Lachesis\" (2:43)}} c. \"Atropos\"",
     "The Three Fates"),
    ("Nothin{{'}}", "Nothin'"),
    ("{{lang|hr|Dok si pored mene}}", "Dok si pored mene"),
    ("[[File:Eye.svg|alt=An eye|18x14px]] No", "No"),
    ("[[Why Don't You Love Me (Hank Williams song)|Why Don't You Love Me (Like You Used to Do)?",
     "Why Don't You Love Me (Like You Used to Do)?"),
])
def test_a_title_keeps_what_its_templates_render_and_nothing_else(written, title):
    wikitext = "{{Track listing\n| title1 = Intro\n| title2 = " + written + "\n}}"
    assert parse_wikipedia_tracklist(wikitext) == ["Intro", title]
