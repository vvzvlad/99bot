"""Text on pictures: OCR with RapidOCR and a searchable index of what it read.

TextIndex keeps one JSON line per picture message ({"id": ..., "text": ...}) in a file. Nothing here imports the bot,
so the module runs standalone too (tools/build_image_texts.py uses it).
"""
import json
import os
import re

import av
from rapidocr import EngineType, LangRec, ModelType, OCRVersion, RapidOCR

# The OCR can give the capitals of a Latin line as their Russian twins (МЕ, АТ, ВЕ) and back;
# after casefold these are the lowercase pairs of those capitals. It also reads З as 3 and Б as 6 (АРБУЗ as
# АPБY3, БЕЗ as 6Е3), so those digits fold to the letters
TWINS = str.maketrans("abcehkmoptxy36", "авсенкмортхузб")
# Latin letters the OCR also writes inside Russian words, each for the Russian letters it was seen to stand for in the
# chat's base (яzык, rусский, иroрь, миllиардер, уnица, быjо, sкидки, дiаметр, пuво, хочu, сnегом, оnлата, медvедь,
# лаgно): a Russian letter of the query also matches these in the text, but only where the text word, from the start
# of the query word on, has a Russian letter that no Latin letter, digit or fold gives, so "пиво" finds "пuво" and
# not "nubo". One Latin letter can stand for several Russian ones, so they are matched, not folded. The OCR also
# writes b for ы and ь (вbход, здесb), which TWINS has already made в by then; for б it does too, but в matched for б
# would make "бой" find "вой"
LOOKALIKES = {"в": "v", "г": "r", "д": "g", "з": "z", "и": "iu", "л": "jln", "н": "n", "п": "n", "р": "r", "с": "s",
              "у": "u", "ы": "в", "ь": "в"}
RUSSIAN_ONLY = "гджийлпфцчшщъыьэюя"


def _skeleton_table(lookalikes):
    """A translate table sending every letter LOOKALIKES links, directly or through others, to one letter of its group."""
    root = {}

    def find(c):
        while root.get(c, c) != c:
            c = root[c]
        return c

    for russian, latin in lookalikes.items():
        for c in latin:
            root[find(c)] = find(russian)
    return str.maketrans({c: find(c) for c in root})


# texts and query words in this form are compared as a cheap pre-filter: a look-alike match is a match here
SKELETON = _skeleton_table(LOOKALIKES)

# built on the first read, like repost_detector's model; the models are in the image, none is downloaded at runtime
_engine = None


def build_engine(extra=None):
    """The RapidOCR engine on one CPU thread (several runs go in parallel, so its own threading only gets in the way):
    detection PP-OCRv6 tiny, recognition PP-OCRv5 eslav mobile, Russian and English in one model. extra: more RapidOCR
    params on top of these."""
    return RapidOCR(params={
        "Global.log_level": "error",
        "EngineConfig.onnxruntime.intra_op_num_threads": 1,
        "EngineConfig.onnxruntime.inter_op_num_threads": 1,
        "Det.engine_type": EngineType.ONNXRUNTIME, "Det.ocr_version": OCRVersion.PPOCRV6, "Det.model_type": ModelType.TINY,
        "Rec.engine_type": EngineType.ONNXRUNTIME, "Rec.lang_type": LangRec.ESLAV,
        "Rec.model_type": ModelType.MOBILE, "Rec.ocr_version": OCRVersion.PPOCRV5,
        **(extra or {}),
    })


def read_text(path, engine=None):
    """Text RapidOCR reads on the picture, whitespace collapsed to single spaces; '' when there is none.

    A .webm (a video sticker) is read as its first frame. engine: one from build_engine, by default the module's own.
    """
    global _engine
    if engine is None:
        if _engine is None:
            _engine = build_engine()
        engine = _engine
    result = engine(_first_frame(path) if path.endswith(".webm") else path)
    return " ".join(" ".join(result.txts or ()).split())


def _first_frame(path):
    """The first frame of a VP9 video sticker as an RGBA array.

    Decoded by libvpx, not by FFmpeg's own VP9 decoder, which drops the alpha channel: the transparent background then
    comes out black and dark text on it vanishes. Given the alpha, RapidOCR lays the picture on white or black, whichever
    contrasts with it, as it does for a transparent .webp sticker.
    """
    decoder = av.CodecContext.create("libvpx-vp9", "r")
    with av.open(path) as container:
        for packet in container.demux(container.streams.video[0]):
            # the last, empty packet of the demuxer flushes the decoder
            for frame in decoder.decode(packet):
                return frame.to_ndarray(format="rgba")
    raise ValueError(f"no frame in {path}")


def fold(text):
    """The form text is compared in: case, ё, Latin-Russian twin letters and the digits 3 and 6 (з, б) folded,
    punctuation and spacing dropped."""
    text = text.casefold().replace("ё", "е").translate(TWINS)
    # an apostrophe joins its word: DON'T is found by "dont" as well as "don't"
    text = re.sub(r"['’ʼ`]", "", text)
    return " ".join(re.sub(r"[\W_]+", " ", text).split())


class TextIndex:
    """Texts read off pictures so far: JSON lines in path, in the order they were added."""

    def __init__(self, path):
        self.path = path
        # ids of every message that has a line, empty text included, so no picture is read twice
        self.ids = set()
        # message id -> folded text, only for the messages where something was read
        self._folded = {}
        # message id -> the folded text in SKELETON form, the pre-filter of search
        self._skeleton = {}
        if os.path.exists(path):
            with open(path, "rb") as f:
                data = f.read()
            # a trailing line cut short by a crash is dropped, so the next append starts on a line boundary
            keep = data.rfind(b"\n") + 1
            os.truncate(path, keep)
            for line in data[:keep].decode("utf-8").splitlines():
                row = json.loads(line)
                self._put(row["id"], row["text"])

    def _put(self, msg_id, text):
        self.ids.add(msg_id)
        folded = fold(text)
        if folded:
            self._folded[msg_id] = folded
            self._skeleton[msg_id] = folded.translate(SKELETON)

    def add(self, msg_id, text):
        """Append one line to the file and to the memory."""
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"id": msg_id, "text": text}, ensure_ascii=False) + "\n")
            f.flush()
        self._put(msg_id, text)

    def search(self, query):
        """Ids of the messages whose text holds the query as a phrase, newest first, then of those that hold every word
        of it apart, anywhere and in any order, each the start of a word there, newest first.

        In a phrase the words of the query follow one another in the text, the first one the start of a word there,
        each next one the start of a word or glued to the end of the previous one (the OCR often glues words), except
        after a one-letter word, where gluing would make "с ним" find "снимок": "у нас было" finds "у нас было 9
        планет", "планет" finds "планеты", "бля че я несу" finds "блячея несу", "бля" does not find "рублях".
        The OCR orders what it reads by the top edge, line by line, so on a picture of several columns words of one
        column land apart in the text, the lines of the others between them: "арбуз не опозорился" finds no phrase on
        a sign whose text reads "арбуз еще никто торгово развлекательный центр не опозорился", and finds it by its
        words. A Russian letter of the query also matches the Latin letters LOOKALIKES gives for it: "обеднел" finds
        "обедnел".
        """
        words = fold(query).split()
        if not words:
            return []
        loose = [_loose(w) for w in words]
        phrase = re.compile(r"(?:^| )" + "".join(p + (r"\S* " if len(w) == 1 else r"(?:\S* )?")
                                                 for w, p in zip(words[:-1], loose)) + loose[-1])
        starts = [re.compile(r"(?:^| )" + p) for p in loose]
        # the skeleton test is a cheap pre-filter: the regexes run only where every word occurs up to look-alikes
        skeletons = [w.translate(SKELETON) for w in words]
        # copy() takes a snapshot in one step: the bot adds texts on its event loop while /find searches in a thread
        texts = [(i, self._folded[i]) for i, s in self._skeleton.copy().items() if all(k in s for k in skeletons)]
        in_phrase = [i for i, t in texts if phrase.search(t)]
        taken = set(in_phrase)
        # one word apart is that word as a phrase, already matched
        apart = [] if len(words) == 1 else [i for i, t in texts if i not in taken and all(s.search(t) for s in starts)]
        return sorted(in_phrase, reverse=True) + sorted(apart, reverse=True)


def _loose(word):
    """The regex of a folded query word: as it is, or, where the text word from this point on has a Russian letter of
    RUSSIAN_ONLY, with each Russian letter also matching its LOOKALIKES."""
    exact = re.escape(word)
    if not any(c in LOOKALIKES for c in word):
        return exact
    parts = []
    for k, c in enumerate(word):
        if c not in LOOKALIKES:
            parts.append(re.escape(c))
        elif c in "ыь" and k == len(word) - 1:
            # в for a final ы or ь only where the text word ends with it: a query word matches the start of a text
            # word, and "ты" would find "твой"
            parts.append(rf"(?:{c}|в(?!\S))")
        else:
            parts.append(f"[{c}{LOOKALIKES[c]}]")
    return rf"(?:{exact}|(?=\S*[{RUSSIAN_ONLY}]){''.join(parts)})"
