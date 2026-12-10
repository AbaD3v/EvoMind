import re
from html.parser import HTMLParser

from jsonschema import Draft202012Validator, ValidationError

from evomind.protocol import compact, parse


APPEARANCE_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "accent": {"enum": ["blue", "purple", "green", "red"]},
        "text_size": {"enum": ["small", "normal", "large"]},
        "spacing": {"enum": ["compact", "normal", "roomy"]},
        "sidebar_width": {"enum": ["narrow", "normal", "wide"]},
        "chat_width": {"enum": ["narrow", "normal", "wide"]},
    },
}
UI_PLAN_ATTEMPTS = 5
WIDGET_SOURCE_ATTEMPTS = 5
WIDGET_HANDLER = re.compile(r"\bfunction\s+update\s*\(|\b(?:const|let|var)\s+update\s*=")

APPEARANCE_INSTRUCTIONS = (
    "edit_interface меняет внешний вид самого EvoMind. В arguments укажи только настройки, "
    "которые явно попросил изменить пользователь. accent — цвет акцента, text_size — размер текста, "
    "spacing — расстояния между сообщениями, sidebar_width — ширина сайдбара, chat_width — ширина чата. "
    "При правке карточки, веб-страницы или её рамки выбирай маршрут для карточки. "
    "Если ни одной подходящей настройки нет, выбери direct_answer и объясни доступные параметры. "
    "Текущий вид указан в appearance. Изменения сначала будут предложены пользователю."
)

LIBRARY_BUTTON_REQUEST = re.compile(
    r"\s*(?:пожалуйста,?\s+)?(?:добавь(?:те)?|создай(?:те)?)\s+в\s+(?:шапку|верхнюю\s+панель)\s+"
    r'кнопку\s+(?:«(?P<guillemet_label>[^»\r\n]{1,36})»|"(?P<quoted_label>[^"\r\n]{1,36})")'
    r"(?P<icon>\s+с\s+иконкой\s+(?:из\s+четыр[её]х\s+плиток|widgets))?[.!]\s*"
    r"(?:пусть\s+она\s+открывает|она\s+должна\s+открывать|кнопка\s+должна\s+открывать)\s+"
    r"библиотеку\s+инструментов[.!]?\s*",
    re.IGNORECASE,
)

HISTORY_TRASH_REQUEST = re.compile(
    r"\s*(?:в\s+(?:(?:левом|правом)\s+)?сайдбаре\s+)?добавь(?:те)?\s+(?:кнопку|иконку)\s+"
    r'[«"]?(?:удалить\s+чат|удаления\s+чата)[»"]?\s+'
    r"(?:в\s+иконку\s+|(?:для|у|рядом\s+с)\s+)?кажд(?:ого\s+чата|ым\s+чатом)\s*[.!]?\s*",
    re.IGNORECASE,
)

UI_BUTTON_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["label", "placement", "action"],
    "properties": {
        "label": {"type": "string", "minLength": 1, "maxLength": 36},
        "placement": {"enum": ["header", "composer", "answer"]},
        "action": {"enum": ["open_library", "new_chat", "focus_composer", "copy_answer", "jump_latest"]},
    },
}

UI_CUSTOM_ICONS = ("add", "widgets", "search", "content_copy", "chat_bubble", "arrow_downward", "edit", "download", "upload", "delete")
UI_ICON = {"enum": [None, *UI_CUSTOM_ICONS]}
UI_BUTTON_FIELDS = {**UI_BUTTON_SCHEMA["properties"], "icon": UI_ICON}
UI_ADD_BUTTON = {**UI_BUTTON_SCHEMA, "properties": UI_BUTTON_FIELDS}
HISTORY_TRASH_BUTTON = {"label": "Удалить чат", "placement": "history", "action": "trash_chat", "icon": "delete"}
TRASH_CONFIRMATION = {"anyOf": [{"type": "boolean"}, {"type": "object", "additionalProperties": False,
    "minProperties": 1, "properties": {
        **{key: {"type": "string", "minLength": 1, "maxLength": limit}
           for key, limit in (("title", 90), ("message", 260), ("confirm_label", 36), ("cancel_label", 36))},
        "accent": {"enum": ["red", "purple", "blue", "green"]},
    }}]}
UI_HISTORY_BUTTON = {**UI_ADD_BUTTON, "properties": {
    **UI_BUTTON_FIELDS, **{key: {"const": value} for key, value in HISTORY_TRASH_BUTTON.items() if key != "label"},
    "confirmation": TRASH_CONFIRMATION,
}}
UI_BUILTIN_FIELDS = {"label": UI_BUTTON_FIELDS["label"], "icon": UI_ICON, "hidden": {"type": "boolean"}}
UI_BUILTINS = {
    "open-library": {"label": "Инструменты", "placement": "header", "icon": "widgets"},
    "new-chat": {"label": "Новый чат", "placement": "sidebar", "icon": "add"},
    "history-archive": {"label": "Архив", "placement": "history_filters", "icon": None},
    "history-trash": {"label": "Корзина", "placement": "history_filters", "icon": None},
    "rename-chat": {"label": "Переименовать чат", "placement": "menu", "icon": None},
    "export-chat": {"label": "Скачать чат", "placement": "menu", "icon": None},
    "export-chat-backup": {"label": "Скачать все чаты", "placement": "menu", "icon": None},
    "import-chat": {"label": "Загрузить историю из файла", "placement": "menu", "icon": None},
}
UI_MOVABLE_BLOCKS = {
    "sidebar": {"label": "Сайдбар с историей чатов", "positions": ["left", "right"], "default": "left"},
    "composer": {"label": "Поле ввода сообщения", "positions": ["top", "bottom"], "default": "bottom"},
}
UI_BLOCK_POSITIONS = ("sidebar_top", "sidebar_bottom", "chat_top", "chat_bottom")
WIDGET_LOCATIONS = {"над перепиской": "chat_top", "под перепиской": "chat_bottom",
                    "над историей чатов": "sidebar_top", "под историей чатов": "sidebar_bottom"}
_WIDGET_LOCATION = r"(?:над|под)\s+(?:перепиской|историей\s+чатов)"
NEW_WIDGET_REQUEST = re.compile(
    rf"\A\s*(?:пожалуйста,?\s+)?(?:добавь(?:те)?|создай(?:те)?|сделай(?:те)?\s+новый)\s+"
    rf"(?:(?P<before>{_WIDGET_LOCATION})\s+)?"
    rf"(?:(?:новый|интерактивный|компактный|небольшой)\s+)*виджет\b(?:\s+(?P<after>{_WIDGET_LOCATION}))?",
    re.IGNORECASE,
)
QUOTED_WIDGET_TITLE = re.compile(r'\s*[«“"]([^»”"\r\n]{1,60})[»”"]?\s*[.!?]?\s*\Z')


def new_widget_request(question):
    match = NEW_WIDGET_REQUEST.match(question)
    if match is None:
        return None
    where = " ".join((match["before"] or match["after"] or "").casefold().split())
    title = QUOTED_WIDGET_TITLE.fullmatch(question[match.end():])
    return {"placement": WIDGET_LOCATIONS.get(where), "title": title[1].strip() if title else None}


def _closed(fields):
    return {"type": "object", "required": list(fields), "properties": fields, "additionalProperties": False}


UI_BLOCK_FIELDS = {"title": {"type": "string", "minLength": 1, "maxLength": 60},
                   "placement": {"enum": list(UI_BLOCK_POSITIONS)}}
UI_BLOCK_PROMPT = _closed({"label": UI_BUTTON_FIELDS["label"], "prompt": {"type": "string", "minLength": 1, "maxLength": 280}})
UI_WIDGET_SOURCE = _closed({key: {"type": "string", "minLength": 1, "maxLength": limit}
                            for key, limit in (("html", 4800), ("css", 3600), ("js", 6400))})
UI_WIDGET_PLAN = _closed({"type": {"const": "widget"}, **UI_BLOCK_FIELDS})
UI_SIMPLE_BLOCKS = [
    _closed({"type": {"const": "note"}, **UI_BLOCK_FIELDS, "text": {"type": "string", "minLength": 1, "maxLength": 360}}),
    _closed({"type": {"const": "quick_prompts"}, **UI_BLOCK_FIELDS, "prompts": {
        "type": "array", "minItems": 1, "maxItems": 4, "items": UI_BLOCK_PROMPT,
    }}),
]
UI_WIDGET = _closed({**UI_WIDGET_PLAN["properties"], **UI_WIDGET_SOURCE["properties"]})
UI_WIDGET["properties"]["extensions"] = {"type": "array", "maxItems": 8, "items": UI_WIDGET_SOURCE}
UI_BLOCK = {"anyOf": [*UI_SIMPLE_BLOCKS, UI_WIDGET]}
WIDGET_EXAMPLE = re.compile(r"\b(?:проверка|проверь(?:те)?|контрольный\s+пример)\b", re.IGNORECASE)
WIDGET_CASES_SCHEMA = _closed({"tests": {"type": "array", "maxItems": 4, "items": _closed({
    "input": {"type": "string", "minLength": 1, "maxLength": 60},
    "value": {"type": "string", "minLength": 1, "maxLength": 24},
    "expected": {"type": "array", "minItems": 1, "maxItems": 5, "items": _closed({
        "binding": {"type": "string", "minLength": 1, "maxLength": 60}, "number": {"type": "number"},
    })},
})}})


def widget_examples(generate, question, block):
    if not WIDGET_EXAMPLE.search(question) or not re.search(r"\d", question):
        return []
    parts = [part["html"] for part in [block, *block.get("extensions", [])]]
    messages = [{"role": "system", "content": (
        "Подготовь браузерные проверки виджета из числовых примеров, заданных пользователем. "
        "В input возьми name поля ввода, в value запиши ввод как строку. Для каждого ожидаемого результата "
        "укажи binding из data-bind и ожидаемое число без валюты или процента. Ожидаемые числа берутся из запроса. "
        "Сохрани порядок последовательных вводов. Если примеров с исходным и ожидаемым значением нет, верни tests=[]."
    )}, {"role": "user", "content": compact({"question": question, "html": parts})}]
    planner = getattr(generate, "plan_ui", generate)
    try:
        result = parse(planner(messages, WIDGET_CASES_SCHEMA))
        Draft202012Validator(WIDGET_CASES_SCHEMA).validate(result)
    except (ValueError, ValidationError, RecursionError):
        return []
    return result["tests"]


def ui_edit_changes(custom_ids, builtin_ids, block_ids=None, *, planning=False):
    options = [_closed({"op": {"const": "add"}, "button": {"anyOf": [UI_ADD_BUTTON, UI_HISTORY_BUTTON]}})]
    custom_fields = {**UI_BUTTON_FIELDS, "placement": {"enum": [*UI_BUTTON_FIELDS["placement"]["enum"], "history"]},
                     "action": {"enum": [*UI_BUTTON_FIELDS["action"]["enum"], "trash_chat"]},
                     "confirmation": TRASH_CONFIRMATION}
    for ids, fields in ((custom_ids, custom_fields), (builtin_ids, UI_BUILTIN_FIELDS)):
        if not ids:
            continue
        target = {"id": {"enum": ids}}
        patch = {"type": "object", "properties": fields, "additionalProperties": False, "minProperties": 1}
        options.extend((_closed({"op": {"const": "update"}, **target, "patch": patch}),
                        _closed({"op": {"const": "remove"}, **target})))
    if block_ids is not None:
        block_schema = {"anyOf": [*UI_SIMPLE_BLOCKS, UI_WIDGET_PLAN]} if planning else UI_BLOCK
        options.append(_closed({"op": {"const": "add_block"}, "block": block_schema}))
        for block, spec in UI_MOVABLE_BLOCKS.items():
            options.append(_closed({"op": {"const": "move_block"}, "id": {"const": block},
                                    "placement": {"enum": spec["positions"]}}))
        if block_ids:
            target = {"id": {"enum": block_ids}}
            options.extend((_closed({"op": {"const": "move_block"}, **target, "placement": UI_BLOCK_FIELDS["placement"]}),
                            _closed({"op": {"const": "remove_block"}, **target})))
    return {"type": "array", "minItems": 1, "maxItems": 5, "items": {"anyOf": options}}


UI_BUTTON_INSTRUCTIONS = (
    "Составь полный список запрошенных правок интерфейса EvoMind. "
    "Выдели все запрошенные изменения, включая действия после «и», «затем» и в отдельных предложениях. "
    "Каждая затронутая кнопка или блок должны получить свою операцию. Не придумывай дополнительные изменения. "
    "В ui_buttons перечислены доступные кнопки и их id, надписи, места и иконки. "
    "Для каждой добавленной кнопки верни add с button, даже если кнопка с тем же действием уже есть. "
    "Для изменения существующей верни update с её id и patch. В patch укажи только запрошенные поля. "
    "Для удаления кнопки верни remove с её id. Поле replaces не входит в операции add и update. "
    "history-trash открывает корзину над списком чатов, history-archive открывает архив. "
    "Кнопка корзины и иконки с action=trash_chat у отдельных чатов — разные элементы. "
    "Если пользователь поручает выбрать другое название, придумай подходящую краткую подпись и передай её в patch.label. "
    "Для новой подписи history-trash, которую поручено придумать, назови папку или её содержимое существительным, "
    "например «Удалённые». Если пользователь указал точную подпись, сохрани её дословно. "
    "Если переносят иконку между кнопками, возьми значение icon у исходной кнопки из списка и установи у второй. "
    "Когда просят убрать исходную кнопку, включи отдельный remove в тот же список changes. "
    "Для восстановления встроенной кнопки передай hidden=false. icon=null убирает иконку. "
    "Позиции добавленных кнопок: header (шапка), composer (над вводом), answer (под ответом). "
    "Действия добавленных кнопок: open_library (библиотека), new_chat (новый чат), focus_composer (поле ввода), "
    "copy_answer (копировать ответ), jump_latest (к последнему сообщению). "
    "Для удаления чата через иконку в каждой строке истории добавь одну кнопку с placement=history, action=trash_chat "
    "и icon=delete. Она позволяет переместить выбранный чат в корзину. Если пользователь просит спросить перед "
    "удалением, обнови существующую кнопку с action=trash_chat по её id. Передай patch с confirmation=true. "
    "Поле confirmation относится только к action=trash_chat. Значение false отключает диалог удаления. "
    "Для своего текста или акцента укажи объект confirmation с нужными полями "
    "title, message, confirm_label, cancel_label, accent. В тексте {chat} подставит название выбранного чата. "
    "Дословно переноси явно заданные надписи целиком. В объекте confirmation можно менять отдельные поля. "
    "Сведения о текущем диалоге есть в ui_buttons. Не повторяй уже применённые настройки в качестве правки. "
    "Функции встроенных кнопок фиксированы. Верни только JSON по схеме."
)

UI_LAYOUT_INSTRUCTIONS = (
    " В ui_layout указаны существующие блоки. Сайдбар с историей — блок sidebar, его можно перенести в left или right. "
    "Для поля ввода composer доступны top и bottom. Для переноса используй move_block с id блока и placement. "
    "Новый блок добавь через add_block. Тип note выводит заголовок title и текст text. Тип quick_prompts выводит title "
    "и prompts с надписью label и текстом prompt, который попадёт в поле ввода при нажатии. "
    "Новый блок можно поместить над историей sidebar_top, под историей sidebar_bottom, над перепиской chat_top "
    "или под перепиской chat_bottom. Теми же placement можно перемещать добавленные блоки по их id. "
    "Кнопка с запросом внутри блока быстрых запросов — элемент prompts нового блока, а не отдельная кнопка интерфейса. "
    "Если просят и перенести существующий блок, и добавить новый, включи обе операции в changes. "
    "remove_block удаляет только добавленный блок. Если просят только переместить сайдбар, выдай один move_block."
    " Для авторского блока, виджета, вычислений, своего дизайна или взаимодействий выбери type=widget. "
    "Укажи только title и placement. HTML, CSS и JavaScript для него ты напишешь следующим шагом. "
    "Все поля, кнопки и действия внутри виджета входят в одну операцию add_block."
)


class UIEditRejected(ValueError):
    pass


class _WidgetMarkup(HTMLParser):
    def __init__(self):
        super().__init__()
        self.has_content = False

    def handle_starttag(self, tag, attrs):
        if tag in {"html", "head", "body", "script", "style", "link", "iframe", "object", "embed", "meta", "base"}:
            raise ValueError("В html нужен фрагмент разметки, стили и скрипт запиши в соответствующие поля.")
        if any(key.startswith("on") or key in {"src", "href", "action", "formaction", "srcdoc"} for key, _ in attrs):
            raise ValueError("Задавай действия через data-action. Используй только локальные элементы блока.")
        self.has_content = True


def check_widget(source):
    markup = _WidgetMarkup()
    markup.feed(source["html"])
    markup.close()
    if not markup.has_content or not source["css"].strip():
        raise ValueError("Заполни html разметкой и css стилями блока.")
    if not WIDGET_HANDLER.search(source["js"]):
        raise ValueError("В готовом блоке нужен обработчик update(action, values, state).")
    for extension in source.get("extensions", []):
        check_widget(extension)
    for key, field in UI_WIDGET_SOURCE["properties"].items():
        if sum(len(part[key]) for part in [source, *source.get("extensions", [])]) > field["maxLength"]:
            raise ValueError(f"Сократи {key}, чтобы исходники блока вместе поместились в предпросмотр.")


def _write_widget(generate, question, block, *, mode="create", feedback=None):
    writer = getattr(generate, "write_widget", generate)
    messages = [{"role": "system", "content": (
        "Ты автор интерактивного блока EvoMind. Придумай компактный интерфейс для запрошенной задачи и напиши "
        "полные html, css и js. Заголовок уже выведен. HTML — фрагмент с обычными элементами и формами. "
        "Кнопкам ставь data-action='имя', полям ставь name, для пересчёта при вводе полю добавь data-action. "
        "Элемент с data-bind='ключ' показывает текст из state[ключ]. Контейнер с data-html='ключ' выводит "
        "сгенерированную локальную разметку. data-visible='ключ' показывает элемент при истинном значении. "
        "В поле js напиши только тело обработчика update(action, values, state). EvoMind добавит объявление функции. "
        "В теле верни объект нового состояния с ключами для привязок. Пример тела js: "
        "return {count: action === 'init' ? 0 : state.count + 1}; "
        "При первом вызове action='init', state={}. Явно верни начальные значения для всех "
        "привязок и переменных, с которыми работаешь дальше. values содержит текущие значения полей "
        "по name, числа передаются строками, чекбоксы как boolean. Каждое data-action вызывает update. "
        "Вся логика работает в отдельном Worker без document и window. Для разметки используй HTML контейнеры, "
        "текст, списки, формы, progress, meter или таблицы. Рисуй фигуры стилями CSS. Без библиотек, ссылок и внешних ресурсов. "
        "Рабочий блок появится прямо в ответе. Сам выбери палитру, композицию и визуальную иерархию по задаче. "
        "Напиши самостоятельный CSS для тёмного интерфейса с различимыми состояниями элементов и гибкой шириной. "
        "Если детали открыты, выбери простое полезное поведение по названию блока. Для небольшой задачи пиши компактную "
        "разметку, несколько CSS-правил и короткий update. Оставь только нужные для работы подписи. "
        "Используй язык запроса. Только JSON."
    )}, {"role": "user", "content": compact({"question": question, "block": block,
                                               **({"browser_error": feedback} if feedback else {})})}]
    schema = UI_WIDGET_SOURCE
    if mode == "extend":
        messages[0]["content"] += (
            " Ты пишешь только ДОПОЛНЕНИЕ к показанным исходникам block. Хост сохранит исходные поля, стили и "
            "обработчик и поместит фрагмент в этот же виджет. Верни только новые элементы html, их css и тело "
            "обработчика для новых действий. Прежние элементы уже видны на экране. Дополнение получает свои поля, "
            "действия и состояние. У числового поля, допускающего дроби, ставь step='any'. "
            "Для каждого нового поля укажи понятную подпись и единицу результата. Выводи именно запрошенную единицу."
        )
    elif mode == "edit":
        messages[0]["content"] += (
            " Это правка открытого блока. В block переданы точные текущие html, css и js. "
            "Внеси запрошенное изменение в эти исходники. Сохрани прежние возможности, оформление и рабочие "
            "элементы, кроме тех, которые пользователь попросил заменить. Для разных действий используй "
            "разные data-action и обработай каждое по его имени. Верни полную новую версию трёх исходников."
        )
        if block.get("extensions"):
            schema = {**schema, "properties": {**schema["properties"], "extensions": UI_WIDGET["properties"]["extensions"]}}
            messages[0]["content"] += (
                " В extensions находятся независимые части этого же блока. Не дублируй их в основной части. "
                "Чтобы изменить их, верни массив extensions целиком. Если его пропустить, эти части останутся прежними."
            )
    if feedback:
        messages[0]["content"] += (
            " Эта версия уже проверена в браузере. browser_error содержит сбой выполнения. Исправь причину, "
            "сохрани смысл исходного запроса, поддержи запуск и действия на допустимых значениях и с пустыми полями."
        )
    for attempt in range(WIDGET_SOURCE_ATTEMPTS):
        raw = writer(messages, schema)
        try:
            source = parse(raw)
            Draft202012Validator(schema).validate(source)
            script = source["js"]
            if not script.strip():
                raise ValueError("В js нужно тело обработчика с return для начального состояния и действий.")
            if not WIDGET_HANDLER.search(script):
                source["js"] = "function update(action, values, state) {\n" + script + "\n}"
            if mode == "extend":
                widget = {**block, "extensions": [*block.get("extensions", []), source]}
            else:
                widget = {**block, **source}
            Draft202012Validator(UI_WIDGET).validate(widget)
            check_widget(widget)
            if mode == "edit" and widget == block:
                raise ValueError("Исходники остались прежними. Внеси запрошенную правку.")
        except (ValueError, ValidationError, RecursionError) as error:
            reason = error.message if isinstance(error, ValidationError) else str(error)
            if attempt + 1 == WIDGET_SOURCE_ATTEMPTS:
                raise UIEditRejected("Не удалось подготовить исходный код блока. " + reason[:240]) from error
            messages[2:] = [{"role": "assistant", "content": raw},
                            {"role": "user", "content": "Исправь исходники по результату проверки. " + reason[:350]}]
        else:
            return widget


def _write_widgets(generate, question, changes, written):
    result = []
    for change in changes:
        block = change.get("block", {})
        if block.get("type") == "widget":
            key = compact(block)
            if key not in written:
                written[key] = _write_widget(generate, question, block)
            change = {**change, "block": written[key]}
        result.append(change)
    return result


def preview_widget_target(generate, question, changes):
    widgets = {str(index): change["block"] for index, change in enumerate(changes)
               if change.get("block", {}).get("type") == "widget"}
    targets = [f"{mode}:{key}" for key in widgets for mode in ("extend", "edit")]
    schema = _closed({"target": {"enum": [*targets, "other", *(["ambiguous"] if len(widgets) > 1 else [])]}})
    cards = [{"id": key, "title": block["title"], "placement": block["placement"],
              "controls": [part["html"][:640] for part in [block, *block.get("extensions", [])]]}
             for key, block in widgets.items()]
    messages = [{"role": "system", "content": (
        "Определи, просит ли пользователь доработать виджет, открытый в предпросмотре. "
        "Для добавления самостоятельной возможности или нового элемента, сохраняя текущие действия, верни "
        "extend:id. Для изменения существующей разметки, поведения прежних элементов или оформления верни edit:id. "
        "Короткая просьба может подразумевать этот блок без его названия. "
        "Если нужен ответ на вопрос, отдельное вычисление, другой элемент интерфейса или новый самостоятельный блок, "
        "верни other. Если под правку подходят несколько блоков и цель неясна, верни ambiguous."
    )}, {"role": "user", "content": compact({"question": question, "widgets": cards})}]
    result = parse(getattr(generate, "route", generate)(messages, schema))
    Draft202012Validator(schema).validate(result)
    return result["target"]


def revise_widget(generate, question, changes, index, mode, *, feedback=None):
    block = _write_widget(generate, question, changes[index]["block"], mode=mode, feedback=feedback)
    return [*changes[:index], {**changes[index], "block": block}, *changes[index + 1:]]


def plan_ui_edits(generate, question, inventory, layout=None, *, validate=None, improve=False, appearance=None):
    library_button = LIBRARY_BUTTON_REQUEST.fullmatch(question) if not improve else None
    if library_button:
        label = (library_button["guillemet_label"] or library_button["quoted_label"]).strip()
        if not label:
            raise UIEditRejected("Укажи надпись новой кнопки.")
        button = {"label": label, "placement": "header", "action": "open_library"}
        if library_button["icon"]:
            button["icon"] = "widgets"
        changes = [{"op": "add", "button": button}]
        if validate is not None:
            try:
                validate(changes)
            except ValueError as error:
                raise UIEditRejected(str(error)) from error
        return changes
    if getattr(generate, "tools_only", False) and HISTORY_TRASH_REQUEST.fullmatch(question):
        if any(button.get("placement") == "history" for button in inventory):
            raise UIEditRejected("В каждой строке истории уже есть кнопка удаления чата.")
        return [{"op": "add", "button": dict(HISTORY_TRASH_BUTTON)}]
    widget_request = new_widget_request(question) if layout is not None and not improve else None
    if widget_request and widget_request["title"] and widget_request["placement"]:
        block = _write_widget(generate, question, {"type": "widget", **widget_request})
        changes = [{"op": "add_block", "block": block}]
        if validate is not None:
            validate(changes)
        return changes
    custom = [button["id"] for button in inventory if not button["builtin"]]
    builtin = [button["id"] for button in inventory if button["builtin"]]
    block_ids = [block["id"] for block in layout if not block["builtin"]] if layout is not None else None
    changes_schema = ui_edit_changes(custom, builtin, block_ids, planning=True)
    request = {"question": question, "ui_buttons": inventory}
    if layout is not None:
        request["ui_layout"] = layout
    instructions = ((UI_LAYOUT_INSTRUCTIONS.strip() + " " if layout is not None else "") + UI_BUTTON_INSTRUCTIONS +
                    " Когда детали поручено выбрать тебе или они не влияют на цель, прими разумное решение сам. "
                    "Для нового виджета с понятным названием определи подходящее поведение без уточнений. "
                    "Верни clarification, только если без важной информации нельзя подготовить работающую правку.")
    if improve:
        request["appearance"] = appearance or {}
        instructions += (
            " Ты сам выбираешь одно цельное улучшение интерфейса. Учитывай текущие настройки appearance и раскладку. "
            "Улучшай читаемость, доступ к действиям или практичность рабочего пространства. Для одной правки оформления "
            "используй op=appearance с patch. Поля accent, text_size, spacing, sidebar_width и chat_width описывают "
            "акцент, размер текста, отступы, ширину сайдбара и чата. Допустимы и улучшения раскладки, и полезный новый блок. "
            "Выбирай конкретную правку самостоятельно."
        )
        options = [choice for choice in changes_schema["items"]["anyOf"]
                   if choice["properties"]["op"]["const"] in {"add_block", "move_block"}]
        options.append(_closed({"op": {"const": "appearance"}, "patch": {**APPEARANCE_SCHEMA, "minProperties": 1}}))
        changes_schema = {**changes_schema, "maxItems": 1, "items": {"anyOf": options}}
    planner = getattr(generate, "plan_ui", generate)
    review = None if improve else getattr(generate, "review_chain", None)
    requested_count = 1
    written = {}
    for _ in range(UI_PLAN_ATTEMPTS):
        plan = None
        try:
            schema = {"anyOf": [_closed({"changes": {**changes_schema, "minItems": requested_count}}),
                                _closed({"clarification": {"type": "string", "minLength": 1, "maxLength": 350}})]}
            messages = [{"role": "system", "content": instructions}, {"role": "user", "content": compact(request)}]
            plan = parse(planner(messages, schema))
            Draft202012Validator(schema).validate(plan)
            if "clarification" in plan:
                raise UIEditRejected(plan["clarification"])
            if widget_request and not any(
                edit["op"] == "add_block" and edit["block"]["type"] == "widget" and
                (not widget_request["placement"] or edit["block"]["placement"] == widget_request["placement"])
                for edit in plan["changes"]
            ):
                raise ValueError("Запрошен новый виджет. Включи add_block с type=widget и указанным местом.")
            changes = _write_widgets(generate, question, plan["changes"], written)
            if validate is not None:
                validate(changes)
            if review is None:
                return changes
            review_schema = _closed({"requested_count": {"enum": [1, 2, 3, 4, 5]},
                                     "verdict": {"enum": ["complete", "missing", "incorrect"]}})
            review_messages = [{"role": "system", "content": (
                "Посчитай requested_count по question. Считай одну операцию на каждую изменяемую, добавляемую или "
                "удаляемую кнопку или блок. Содержимое, поля, кнопки и логика внутри нового widget или quick_prompts "
                "входят в одну операцию. Собственная логика нового блока требует type=widget. "
                "Для обычной кнопки add проверь подпись, место, иконку и штатное действие. "
                "Действие open_library открывает библиотеку инструментов. Иконка из четырёх плиток — widgets. "
                "По явной просьбе можно добавить новую кнопку с таким же действием, как у существующей кнопки. "
                "Разные подписи позволяют иметь обе кнопки одновременно. Назначение и иконка новой кнопки входят в её add. "
                "Запрос подтверждения перед удалением чата требует update существующей кнопки trash_chat с confirmation. "
                "Настройки и надписи одного диалога подтверждения входят в одну операцию над этой кнопкой. "
                "Когда просят самостоятельно переименовать history-trash, оцени, обозначает ли подпись папку удалённых чатов. "
                "Команда «Удалить» не описывает открытие папки. Явно заданную пользователем подпись сохраняй дословно. "
                "Проверь, что update вносит реальное изменение по сравнению с ui_buttons. "
                "Запрос перенести один блок и добавить второй содержит две операции. "
                "Просьба показать предпросмотр не считается операцией редактирования. "
                "Если модель сама выбрала детали, проверь только явно запрошенный результат. Незакрытая кавычка "
                "в названии не делает запрос неполным. Код виджета уже присутствует в changes; его элементы входят "
                "в одну операцию, а выполнение кода будет проверено в браузере. "
                "Сравни каждую операцию из question с changes. verdict=complete означает, что все операции "
                "учтены и верны, missing означает пропуск, incorrect — неверную или лишнюю операцию."
            )}, {"role": "user", "content": compact({"question": question, "ui_buttons": inventory,
                                                       "ui_layout": layout, "changes": changes})}]
            result = parse(review(review_messages, review_schema))
            Draft202012Validator(review_schema).validate(result)
            requested_count = result["requested_count"]
            widget_only = len(changes) == 1 and changes[0].get("block", {}).get("type") == "widget"
            if len(changes) == requested_count and (result["verdict"] == "complete" or
                                                     (widget_only and result["verdict"] == "missing")):
                return changes
            if result["verdict"] == "missing" or len(changes) != requested_count:
                request["review_issue"] = (f"Ожидаемое число правок — {requested_count}. "
                                           "Сверь список с запросом и включи все действия.")
            else:
                request["review_issue"] = "Сверь тип правки, цель и поля операции с запросом."
        except UIEditRejected:
            raise
        except ValidationError as error:
            request["review_issue"] = "Сверь поля плана со схемой. " + error.message[:220]
        except (ValueError, RecursionError) as error:
            request["review_issue"] = "Исправь правку по результату проверки. " + str(error)[:240]
        if isinstance(plan, dict) and isinstance(plan.get("changes"), list):
            request["previous_changes"] = plan["changes"]
    raise UIEditRejected("Не удалось подготовить правку интерфейса. " + request["review_issue"])

LIBRARY_REPLACEMENT_LABEL = UI_BUTTON_SCHEMA["properties"]["label"]
LIBRARY_REPLACEMENT_BUTTON = {
    "type": "object", "additionalProperties": False,
    "required": ["label", "placement", "action", "icon", "replaces"],
    "properties": {
        "label": LIBRARY_REPLACEMENT_LABEL,
        "placement": {"const": "header"},
        "action": {"const": "open_library"},
        "icon": {"const": "widgets"},
        "replaces": {"const": "open-library"},
    },
}
