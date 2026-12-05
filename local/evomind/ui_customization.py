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

APPEARANCE_INSTRUCTIONS = (
    "edit_interface меняет внешний вид самого EvoMind. В arguments укажи только настройки, "
    "которые явно попросил изменить пользователь. accent — цвет акцента, text_size — размер текста, "
    "spacing — расстояния между сообщениями, sidebar_width — ширина сайдбара, chat_width — ширина чата. "
    "При правке карточки, веб-страницы или её рамки выбирай маршрут для карточки. "
    "Если ни одной подходящей настройки нет, выбери direct_answer и объясни доступные параметры. "
    "Текущий вид указан в appearance. Изменения сначала будут предложены пользователю."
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

UI_CUSTOM_ICONS = ("add", "widgets", "search", "content_copy", "chat_bubble", "arrow_downward", "edit", "download", "upload")
UI_ICON = {"enum": [None, *UI_CUSTOM_ICONS]}
UI_BUTTON_FIELDS = {**UI_BUTTON_SCHEMA["properties"], "icon": UI_ICON}
UI_ADD_BUTTON = {**UI_BUTTON_SCHEMA, "properties": UI_BUTTON_FIELDS}
UI_BUILTIN_FIELDS = {"label": UI_BUTTON_FIELDS["label"], "icon": UI_ICON, "hidden": {"type": "boolean"}}
UI_BUILTINS = {
    "open-library": {"label": "Инструменты", "placement": "header", "icon": "widgets"},
    "new-chat": {"label": "Новый чат", "placement": "sidebar", "icon": "add"},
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


def ui_edit_changes(custom_ids, builtin_ids, block_ids=None, *, planning=False):
    options = [_closed({"op": {"const": "add"}, "button": UI_ADD_BUTTON})]
    for ids, fields in ((custom_ids, UI_BUTTON_FIELDS), (builtin_ids, UI_BUILTIN_FIELDS)):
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
    "Для каждой добавленной кнопки верни add с button. Для изменения существующей верни update с её id и patch. "
    "В patch укажи только поля, которые просили изменить. Для удаления кнопки верни remove с её id. "
    "Если переносят иконку между кнопками, возьми значение icon у исходной кнопки из списка и установи у второй. "
    "Когда просят убрать исходную кнопку, включи отдельный remove в тот же список changes. "
    "Для восстановления встроенной кнопки передай hidden=false. icon=null убирает иконку. "
    "Позиции добавленных кнопок: header (шапка), composer (над вводом), answer (под ответом). "
    "Действия добавленных кнопок: open_library (библиотека), new_chat (новый чат), focus_composer (поле ввода), "
    "copy_answer (копировать ответ), jump_latest (к последнему сообщению). "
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
    if not re.search(r"\bfunction\s+update\s*\(", source["js"]):
        raise ValueError("В js объяви функцию update(action, values, state).")
    for extension in source.get("extensions", []):
        check_widget(extension)
    for key, field in UI_WIDGET_SOURCE["properties"].items():
        if sum(len(part[key]) for part in [source, *source.get("extensions", [])]) > field["maxLength"]:
            raise ValueError(f"Сократи {key}, чтобы исходники блока вместе поместились в предпросмотр.")


def _write_widget(generate, question, block, *, mode="create"):
    writer = getattr(generate, "write_widget", generate)
    messages = [{"role": "system", "content": (
        "Ты автор интерактивного блока EvoMind. Придумай компактный интерфейс для запрошенной задачи и напиши "
        "полные html, css и js. Заголовок уже выведен. HTML — фрагмент с обычными элементами и формами. "
        "Кнопкам ставь data-action='имя', полям ставь name, для пересчёта при вводе полю добавь data-action. "
        "Элемент с data-bind='ключ' показывает текст из state[ключ]. Контейнер с data-html='ключ' выводит "
        "сгенерированную локальную разметку. data-visible='ключ' показывает элемент при истинном значении. "
        "В js объяви function update(action, values, state) и верни объект нового состояния с ключами "
        "для привязок. При первом вызове action='init', state={}. Явно верни начальные значения для всех "
        "привязок и переменных, с которыми работаешь дальше. values содержит текущие значения полей "
        "по name, числа передаются строками, чекбоксы как boolean. Каждое data-action вызывает update. "
        "Вся логика работает в отдельном Worker без document и window. Для разметки используй HTML контейнеры, "
        "текст, списки, формы, progress, meter или таблицы. Рисуй фигуры стилями CSS. Без библиотек, ссылок и внешних ресурсов. "
        "Пиши самостоятельный CSS для тёмного интерфейса, подписи на языке запроса. Только JSON."
    )}, {"role": "user", "content": compact({"question": question, "block": block})}]
    schema = UI_WIDGET_SOURCE
    if mode == "extend":
        messages[0]["content"] += (
            " Ты пишешь только ДОПОЛНЕНИЕ к показанным исходникам block. Хост сохранит исходные поля, стили и "
            "обработчик и поместит фрагмент в этот же виджет. Верни только новые элементы html, их css, функцию "
            "update для новых действий. Прежние элементы уже видны на экране. Дополнение получает свои поля, "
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
    for attempt in range(2):
        raw = writer(messages, schema)
        try:
            source = parse(raw)
            Draft202012Validator(schema).validate(source)
            if mode == "extend":
                widget = {**block, "extensions": [*block.get("extensions", []), source]}
            else:
                widget = {**block, **source}
            Draft202012Validator(UI_WIDGET).validate(widget)
            check_widget(widget)
            if mode == "edit" and widget == block:
                raise ValueError("Исходники остались прежними. Внеси запрошенную правку.")
        except (ValueError, ValidationError, RecursionError) as error:
            if attempt:
                raise UIEditRejected("Не удалось подготовить исходный код блока для предпросмотра.") from error
            messages.extend([{"role": "assistant", "content": raw},
                             {"role": "user", "content": "Исправь исходники. " + str(error)[:350]}])
        else:
            return widget


def _write_widgets(generate, question, changes):
    for change in changes:
        if change.get("block", {}).get("type") == "widget":
            change["block"] = _write_widget(generate, question, change["block"])
    return changes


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


def revise_widget(generate, question, changes, index, mode):
    block = _write_widget(generate, question, changes[index]["block"], mode=mode)
    return [*changes[:index], {**changes[index], "block": block}, *changes[index + 1:]]


def plan_ui_edits(generate, question, inventory, layout=None):
    custom = [button["id"] for button in inventory if not button["builtin"]]
    builtin = [button["id"] for button in inventory if button["builtin"]]
    block_ids = [block["id"] for block in layout if not block["builtin"]] if layout is not None else None
    changes_schema = ui_edit_changes(custom, builtin, block_ids, planning=True)
    request = {"question": question, "ui_buttons": inventory}
    if layout is not None:
        request["ui_layout"] = layout
    instructions = ((UI_LAYOUT_INSTRUCTIONS.strip() + " " if layout is not None else "") + UI_BUTTON_INSTRUCTIONS +
                    " Если хотя бы часть запроса неоднозначна или недоступна, "
                    "верни clarification. Не заменяй пропущенную правку частичным планом.")
    review = getattr(generate, "review_chain", None)
    requested_count = 1
    for _ in range(2):
        try:
            schema = {"anyOf": [_closed({"changes": {**changes_schema, "minItems": requested_count}}),
                                _closed({"clarification": {"type": "string", "minLength": 1, "maxLength": 350}})]}
            messages = [{"role": "system", "content": instructions}, {"role": "user", "content": compact(request)}]
            plan = parse(generate(messages, schema))
            Draft202012Validator(schema).validate(plan)
            if "clarification" in plan:
                raise UIEditRejected(plan["clarification"])
            if review is None:
                return _write_widgets(generate, question, plan["changes"])
            review_schema = _closed({"requested_count": {"enum": [1, 2, 3, 4, 5]},
                                     "verdict": {"enum": ["complete", "missing", "incorrect"]}})
            review_messages = [{"role": "system", "content": (
                "Посчитай requested_count по question. Считай одну операцию на каждую изменяемую, добавляемую или "
                "удаляемую кнопку или блок. Содержимое, поля, кнопки и логика внутри нового widget или quick_prompts "
                "входят в одну операцию. Для собственной логики и дизайна требуется type=widget. "
                "Запрос перенести один блок и добавить второй содержит две операции. "
                "Просьба показать предпросмотр не считается операцией редактирования. "
                "Сравни каждую операцию из question с changes. verdict=complete означает, что все операции "
                "учтены и верны, missing означает пропуск, incorrect — неверную или лишнюю операцию."
            )}, {"role": "user", "content": compact({**request, **plan})}]
            result = parse(review(review_messages, review_schema))
            Draft202012Validator(review_schema).validate(result)
            requested_count = result["requested_count"]
            if result["verdict"] == "complete" and len(plan["changes"]) == requested_count:
                return _write_widgets(generate, question, plan["changes"])
            request["review_issue"] = (f"В запросе {requested_count} операций. Сверь каждую с предыдущим планом "
                                       "и включи все операции с правильными целями и позициями.")
            request["previous_changes"] = plan["changes"]
        except UIEditRejected:
            raise
        except (ValueError, ValidationError, RecursionError):
            request["review_issue"] = "Исправь структуру или значения плана. Проверь все действия из запроса."
    raise UIEditRejected("Уточни правки интерфейса. " + request["review_issue"])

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
