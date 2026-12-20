"""Названия классов COCO (YOLO) по-русски: для карточек шотов и запросов get_objects."""

COCO_RU = {
    "person": "человек", "bicycle": "велосипед", "car": "машина", "motorcycle": "мотоцикл", "airplane": "самолёт",
    "bus": "автобус", "train": "поезд", "truck": "грузовик", "boat": "лодка", "traffic light": "светофор",
    "fire hydrant": "гидрант", "stop sign": "знак стоп", "parking meter": "паркомат", "bench": "скамейка",
    "bird": "птица", "cat": "кошка", "dog": "собака", "horse": "лошадь", "sheep": "овца", "cow": "корова",
    "elephant": "слон", "bear": "медведь", "zebra": "зебра", "giraffe": "жираф", "backpack": "рюкзак", "umbrella": "зонт",
    "handbag": "сумка", "tie": "галстук", "suitcase": "чемодан", "frisbee": "фрисби", "skis": "лыжи",
    "snowboard": "сноуборд", "sports ball": "мяч", "kite": "воздушный змей", "baseball bat": "бита",
    "baseball glove": "бейсбольная перчатка", "skateboard": "скейтборд", "surfboard": "сёрфборд",
    "tennis racket": "ракетка", "bottle": "бутылка", "wine glass": "бокал", "cup": "чашка", "fork": "вилка",
    "knife": "нож", "spoon": "ложка", "bowl": "миска", "banana": "банан", "apple": "яблоко", "sandwich": "сэндвич",
    "orange": "апельсин", "broccoli": "брокколи", "carrot": "морковь", "hot dog": "хот-дог", "pizza": "пицца",
    "donut": "пончик", "cake": "торт", "chair": "стул", "couch": "диван", "potted plant": "растение",
    "bed": "кровать", "dining table": "стол", "toilet": "унитаз", "tv": "телевизор", "laptop": "ноутбук",
    "mouse": "мышь", "remote": "пульт", "keyboard": "клавиатура", "cell phone": "телефон", "microwave": "микроволновка",
    "oven": "духовка", "toaster": "тостер", "sink": "раковина", "refrigerator": "холодильник", "book": "книга",
    "clock": "часы", "vase": "ваза", "scissors": "ножницы", "teddy bear": "плюшевый мишка", "hair drier": "фен",
    "toothbrush": "зубная щётка",
}
RU_TO_COCO = {v: k for k, v in COCO_RU.items()}

# доля кадра, занятая объектом -> слово для карточки
def size_word(area: float) -> str:
    return "крупно" if area >= 0.25 else "средне" if area >= 0.06 else "мелко"


def resolve_label(query: str) -> list[str]:
    """Запрос (русский или английский) -> классы COCO. Русский: целое слово или основа (≥4 букв)."""
    q = query.lower().strip().replace("ё", "е")
    if not q:
        return []
    if q in COCO_RU:
        return [q]
    found = [en for en, ru in COCO_RU.items() if ru.replace("ё", "е") == q]
    if found:
        return found
    if len(q) >= 4:
        found = [en for en, ru in COCO_RU.items() if ru.replace("ё", "е").startswith(q[:max(4, len(q) - 2)])]
        if found:
            return found
    return [en for en in COCO_RU if q in en]
