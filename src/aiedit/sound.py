"""Русские названия событий звука: AudioSet (CED) знает только английские классы (короткие имена, 527 штук)."""

import re

# основа русского слова -> английские слова из названий классов (совпадение по целому слову, без учёта регистра)
RU_TO_EN = {
    "смех": ["laughter", "laugh", "giggle", "chuckle", "snicker"], "смея": ["laughter"], "хохо": ["laughter", "laugh"],
    "хихик": ["giggle", "snicker"],
    "аплодисмент": ["applause", "clapping", "cheering"], "хлопк": ["clapping", "applause"],
    "музык": ["music"], "мелоди": ["music"], "саундтрек": ["soundtrack"],
    "песн": ["singing", "song"], "пени": ["singing", "choir"], "пою": ["singing"], "рэп": ["rapping"],
    "реч": ["speech"], "говор": ["speech", "conversation"], "разговор": ["conversation"],
    "крик": ["shout", "yell", "screaming", "bellow"], "кричит": ["shout", "yell", "screaming"], "визг": ["screaming", "squeal"],
    "плач": ["crying", "baby cry", "wail", "whimper"], "плак": ["crying"],
    "собак": ["dog", "bark", "bow-wow", "howl"], "лай": ["bark", "bow-wow"], "кошк": ["cat", "meow", "purr"],
    "мяу": ["meow"], "птиц": ["bird"], "лошад": ["horse"], "корова": ["cattle", "moo"],
    "выстрел": ["gunshot", "machine gun", "fusillade", "artillery"], "стрельб": ["gunshot", "machine gun", "fusillade"],
    "взрыв": ["explosion", "boom", "burst"], "фейерверк": ["fireworks", "firecracker"], "салют": ["fireworks"],
    "автобус": ["bus"], "машин": ["car", "vehicle", "motor"], "автомобил": ["car"], "мотоцикл": ["motorcycle"],
    "двигател": ["engine"], "самолёт": ["aircraft"], "самолет": ["aircraft"], "вертолёт": ["helicopter"],
    "вертолет": ["helicopter"], "поезд": ["train"], "метро": ["subway"],
    "сирен": ["siren"], "гудок": ["horn", "toot", "honk"], "сигнал": ["horn", "beep", "alarm"], "будильник": ["alarm clock"],
    "дожд": ["rain", "raindrop"], "ветер": ["wind"], "ветр": ["wind"], "гром": ["thunder", "thunderstorm"],
    "вод": ["water", "stream", "waterfall"], "волн": ["waves", "ocean"], "огон": ["fire"], "огн": ["fire"],
    "барабан": ["drum"], "гитар": ["guitar"], "пианин": ["piano"], "фортепиан": ["piano"], "бас": ["bass"],
    "синтезатор": ["synthesizer"], "скрипк": ["violin"], "флейт": ["flute"], "саксофон": ["saxophone"],
    "тишин": ["silence"], "шум": ["noise"], "толп": ["crowd", "chatter", "hubbub"], "шаг": ["walk", "run", "shuffle"],
    "дверь": ["door"], "двери": ["door"], "стук": ["knock", "tap", "thump", "thunk"], "звонок": ["bell", "ringtone", "telephone"],
    "телефон": ["telephone", "ringtone"], "поцелу": ["kiss"], "кашел": ["cough"], "кашл": ["cough"], "чих": ["sneeze"],
    "храп": ["snoring"], "вздох": ["sigh"], "дыхани": ["breathing"], "зевок": ["yawn"], "сердцебиен": ["heart sounds"],
    "свист": ["whistling", "whistle"], "щелчок": ["clicking", "finger snapping"], "клик": ["clicking"],
    "печат": ["typing", "typewriter", "computer keyboard"], "клавиатур": ["computer keyboard", "typing"],
    "эффект": ["sound effect", "whoosh", "boing", "zing"], "пищ": ["beep", "squeak"], "писк": ["beep", "squeak"],
    "техно": ["techno"], "хип-хоп": ["hip hop music"], "рок": ["rock music"], "джаз": ["jazz"], "классик": ["classical music"],
    "электронн": ["electronic music", "electronica"], "танцевальн": ["dance music"], "весёл": ["happy music", "funny music"],
    "груст": ["sad music"], "страшн": ["scary music"], "напряж": ["exciting music"],
}

# как показывать класс в карточках шотов (имена из конфига CED)
EN_TO_RU = {
    "Speech": "речь", "Male speech": "мужская речь", "Female speech": "женская речь", "Child speech": "детская речь",
    "Conversation": "разговор", "Narration": "рассказ", "Speech synthesizer": "синтез речи", "Whispering": "шёпот",
    "Laughter": "смех", "Baby laughter": "детский смех", "Giggle": "хихиканье", "Snicker": "смешок", "Belly laugh": "хохот",
    "Chuckle": "смешок", "Applause": "аплодисменты", "Clapping": "хлопки", "Cheering": "возгласы толпы", "Crowd": "толпа",
    "Hubbub": "гул толпы", "Chatter": "гомон", "Music": "музыка", "Singing": "пение", "Rapping": "рэп", "Song": "песня",
    "Guitar": "гитара", "Electric guitar": "электрогитара", "Piano": "пианино", "Drum": "барабаны", "Drum kit": "ударные",
    "Drum machine": "драм-машина", "Bass guitar": "бас", "Synthesizer": "синтезатор", "Electronic music": "электронная музыка",
    "Hip hop music": "хип-хоп", "Afrobeat": "афробит", "Pop music": "поп-музыка", "Rock music": "рок", "Techno": "техно", "Jazz": "джаз",
    "Classical music": "классика", "Dance music": "танцевальная музыка", "Soundtrack music": "саундтрек",
    "Background music": "фоновая музыка", "Happy music": "весёлая музыка", "Sad music": "грустная музыка",
    "Scary music": "страшная музыка", "Exciting music": "напряжённая музыка", "Funny music": "забавная музыка",
    "Shout": "крик", "Yell": "крик", "Bellow": "рёв", "Screaming": "визг", "Crying": "плач", "Baby cry": "детский плач",
    "Dog": "собака", "Bark": "лай", "Cat": "кошка", "Meow": "мяу", "Bird": "птицы", "Bird vocalization": "птицы",
    "Gunshot": "выстрел", "Machine gun": "автомат", "Fusillade": "стрельба", "Explosion": "взрыв", "Boom": "бум",
    "Fireworks": "салют", "Siren": "сирена", "Car": "машина", "Bus": "автобус", "Vehicle": "транспорт", "Engine": "двигатель",
    "Truck": "грузовик", "Motorcycle": "мотоцикл", "Train": "поезд", "Aircraft": "самолёт", "Helicopter": "вертолёт",
    "Rain": "дождь", "Wind": "ветер", "Thunder": "гром", "Water": "вода", "Fire": "огонь", "Walk": "шаги", "Run": "бег",
    "Door": "дверь", "Knock": "стук", "Telephone": "телефон", "Ringtone": "рингтон", "Alarm": "сигнал", "Beep": "писк",
    "Cough": "кашель", "Sigh": "вздох", "Whistling": "свист", "Heart sounds": "сердцебиение", "Typing": "печать",
    "Sound effect": "звуковой эффект", "Whoosh": "свист воздуха", "Boing": "боинг",
}

# в карточках не показываем: речь описывает транскрипт, остальное это «обстановка», а не событие
CARD_IGNORE = {
    "Speech", "Male speech", "Female speech", "Child speech", "Conversation", "Narration", "Babbling", "Speech synthesizer",
    "Whispering", "Inside", "Outside", "Silence", "Noise", "Static", "Hiss", "Environmental noise", "Mains hum", "White noise",
    "Pink noise", "Radio", "Television", "Reverberation", "Echo", "Field recording", "Distortion", "Hum", "Vibration",
    "Breathing", "Hands", "Throbbing", "Sidetone", "Musical instrument", "Sine wave", "Harmonic",
}

_labels: list[str] | None = None


def load_labels() -> list[str]:
    """527 названий классов из конфига CED (без загрузки самой модели)."""
    global _labels
    if _labels is None:
        import json

        from huggingface_hub import hf_hub_download

        from . import config

        cfg = json.load(open(hf_hub_download(config.CED_REPO, "config.json"), encoding="utf-8"))
        _labels = [cfg["id2label"][str(i)] for i in range(len(cfg["id2label"]))]
    return _labels


def _has_word(text: str, word: str) -> bool:
    return re.search(rf"(?<!\w){re.escape(word)}(?!\w)", text) is not None


def resolve(query: str, labels: list[str]) -> list[str]:
    """Запрос (русский или английский) -> классы AudioSet. Пусто, если ничего не нашлось.
    Повторяющиеся имена классов (в AudioSet несколько «Inside») отдаются один раз."""
    q = query.lower().strip()
    if not q:
        return []
    uniq = list(dict.fromkeys(labels))
    exact = [l for l in uniq if l.lower() == q]
    if exact:
        return exact
    words: list[str] = []
    for stem, en in RU_TO_EN.items():
        if q.startswith(stem) or f" {stem}" in f" {q}":
            words += en
    if not words:
        words = [q]          # английский запрос: слово или фраза в названии класса
    return [l for l in uniq if any(_has_word(l.lower(), w) for w in words)]


def card_name(label: str) -> str:
    return EN_TO_RU.get(label, label.lower())
