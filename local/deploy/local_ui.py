import json
from difflib import unified_diff
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from unicodedata import category

from jsonschema import Draft202012Validator

from evomind.ui_customization import (
    APPEARANCE_SCHEMA, LIBRARY_REPLACEMENT_BUTTON, UI_ADD_BUTTON, UI_BLOCK, UI_BUILTINS, UI_BUILTIN_FIELDS, UI_MOVABLE_BLOCKS,
    UI_HISTORY_BUTTON, check_widget, ui_edit_changes,
)


FILENAME = "local-ui-buttons.mjs"
SOURCE_NAME = f"web/{FILENAME}"
PREFIX = "export default "
MAX_UI_BUTTONS = 8
MAX_UI_STATE_BYTES = 1024 * 1024
EDITABLE_BUTTON = {"anyOf": [UI_ADD_BUTTON, LIBRARY_REPLACEMENT_BUTTON, UI_HISTORY_BUTTON]}
BUTTONS = {"type": "array", "maxItems": MAX_UI_BUTTONS, "items": EDITABLE_BUTTON}
OVERRIDES = {"type": "object", "additionalProperties": False, "properties": {
    key: {"type": "object", "additionalProperties": False, "properties": UI_BUILTIN_FIELDS} for key in UI_BUILTINS
}}
DEFAULT_LAYOUT = {**{key: spec["default"] for key, spec in UI_MOVABLE_BLOCKS.items()}, "blocks": []}
LAYOUT = {"type": "object", "additionalProperties": False, "required": list(DEFAULT_LAYOUT), "properties": {
    **{key: {"enum": spec["positions"]} for key, spec in UI_MOVABLE_BLOCKS.items()},
    "blocks": {"type": "array", "maxItems": 5, "items": UI_BLOCK},
}}
WIDGET_PREVIEW = {"type": "object", "additionalProperties": False, "required": ["revision", "changes"], "properties": {
    "revision": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
    "changes": ui_edit_changes([f"custom:{i + 1}" for i in range(MAX_UI_BUTTONS)], list(UI_BUILTINS),
                               [f"block:{i + 1}" for i in range(LAYOUT["properties"]["blocks"]["maxItems"])]),
}}
LAYOUT_OPS = {"add_block", "move_block", "remove_block"}
PLACE_NAMES = {
    "right": "вправо", "left": "влево", "top": "наверх", "bottom": "вниз",
    "sidebar_top": "над историей чатов", "sidebar_bottom": "под историей чатов",
    "chat_top": "над перепиской", "chat_bottom": "под перепиской",
}
STATE = {"type": "object", "additionalProperties": False, "required": ["buttons", "previous"], "properties": {
    "buttons": BUTTONS, "previous": {"anyOf": [BUTTONS, {"type": "null"}]},
    "overrides": OVERRIDES, "previous_overrides": OVERRIDES,
    "layout": LAYOUT, "previous_layout": LAYOUT,
    "appearance": APPEARANCE_SCHEMA, "previous_appearance": APPEARANCE_SCHEMA,
}}


def _source(state):
    return PREFIX + json.dumps(state, ensure_ascii=False, indent=2) + ";\n"


def _diff(before, after):
    return "".join(unified_diff(before.splitlines(keepends=True), _source(after).splitlines(keepends=True),
                               f"a/{SOURCE_NAME}", f"b/{SOURCE_NAME}"))


def _custom_buttons(state):
    return {f"custom:{index}": button for index, button in enumerate(state["buttons"], 1)}


def _screen(state):
    return {**({"appearance": state["appearance"]} if "appearance" in state else {}),
            "buttons": state["buttons"], "overrides": state.get("overrides", {}),
            "layout": state.get("layout", DEFAULT_LAYOUT)}


def _inventory(state):
    overrides = state.get("overrides", {})
    library_replaced = any(button.get("replaces") == "open-library" for button in state["buttons"])
    builtins = [{"id": key, "builtin": True, **defaults, "hidden": key == "open-library" and library_replaced,
                 **overrides.get(key, {})} for key, defaults in UI_BUILTINS.items()]
    return [*builtins, *({"id": key, "builtin": False, **button} for key, button in _custom_buttons(state).items())]


def _custom_blocks(layout):
    return {f"block:{index}": block for index, block in enumerate(layout["blocks"], 1)}


def _layout_inventory(layout):
    return [{"id": key, "label": spec["label"], "builtin": True, "placement": layout[key]}
            for key, spec in UI_MOVABLE_BLOCKS.items()] + [
        {"id": key, "label": block["title"], "builtin": False, "type": block["type"], "placement": block["placement"]}
        for key, block in _custom_blocks(layout).items()
    ]


def _checked_label(label, kind="Надпись на кнопке"):
    label = label.strip()
    if not label or not all(character.isprintable() or category(character) == "Zs" for character in label):
        raise ValueError(f"{kind} должна быть одной непустой строкой.")
    return label


def _checked_confirmation(confirmation):
    if not isinstance(confirmation, dict):
        return confirmation
    return {key: value if key == "accent" else _checked_label(value, "Надпись в диалоге")
            for key, value in confirmation.items()}


def _snapshot(state, buttons, overrides, *, layout=None):
    result = {"buttons": buttons, "previous": state["buttons"]}
    if state.get("appearance"):
        result.update(appearance=state["appearance"], previous_appearance=state["appearance"])
    if overrides:
        result["overrides"] = overrides
    if state.get("overrides"):
        result["previous_overrides"] = state["overrides"]
    if layout is None:
        layout = state.get("layout", DEFAULT_LAYOUT)
    if layout != DEFAULT_LAYOUT:
        result["layout"] = layout
    if state.get("layout"):
        result["previous_layout"] = state["layout"]
    return result


def _normalize_block(block):
    block = {**block, "title": _checked_label(block["title"], "Подпись блока")}
    if block["type"] == "note":
        block["text"] = block["text"].strip()
        if not block["text"]:
            raise ValueError("Укажи текст заметки.")
    elif block["type"] == "widget":
        check_widget(block)
    else:
        block["prompts"] = [{"label": _checked_label(prompt["label"]), "prompt": prompt["prompt"].strip()}
                            for prompt in block["prompts"]]
        if any(not prompt["prompt"] for prompt in block["prompts"]):
            raise ValueError("Укажи текст каждого быстрого запроса.")
    return block


def _with_layout_changes(layout, edits):
    layout = dict(layout)
    blocks = _custom_blocks(layout)
    additions = []
    targets = set()
    summary = []
    for edit in edits:
        operation = edit["op"]
        if operation == "add_block":
            block = _normalize_block(edit["block"])
            additions.append(block)
            summary.append(f"Добавить блок «{block['title']}» {PLACE_NAMES[block['placement']]}")
            continue
        target = edit["id"]
        if target in targets:
            raise ValueError("Укажи одно новое место или удаление для каждого блока.")
        targets.add(target)
        title = UI_MOVABLE_BLOCKS[target]["label"] if target in UI_MOVABLE_BLOCKS else blocks[target]["title"]
        if operation == "remove_block":
            del blocks[target]
            summary.append(f"Убрать блок «{title}»")
        else:
            placement = edit["placement"]
            if target in UI_MOVABLE_BLOCKS:
                layout[target] = placement
            else:
                blocks[target] = {**blocks[target], "placement": placement}
            summary.append(f"Перенести «{title}» {PLACE_NAMES[placement]}")
    layout["blocks"] = [*blocks.values(), *additions]
    Draft202012Validator(LAYOUT).validate(layout)
    return layout, summary


class RevisionConflict(ValueError):
    pass


class LocalUIButtons:
    def __init__(self, directory):
        self.path = directory / FILENAME
        self.lock = Lock()

    def _read(self):
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            raw = _source({"buttons": [], "previous": None}).encode("utf-8")
        text = raw.decode("utf-8")
        if len(raw) > MAX_UI_STATE_BYTES or not text.startswith(PREFIX) or not text.rstrip().endswith(";"):
            raise ValueError(f"Не удалось прочитать {SOURCE_NAME}.")
        state = json.loads(text.rstrip().removeprefix(PREFIX).removesuffix(";"))
        Draft202012Validator(STATE).validate(state)
        return state, text, sha256(raw).hexdigest()

    @staticmethod
    def _public(state, revision):
        screen = _screen(state)
        return {**screen, "inventory": _inventory(state), "layout_inventory": _layout_inventory(screen["layout"]), "revision": revision,
                "can_undo": state["previous"] is not None}

    @staticmethod
    def _with_button(state, button):
        Draft202012Validator(EDITABLE_BUTTON).validate(button)
        button = {**button, "label": _checked_label(button["label"])}
        if "confirmation" in button:
            button["confirmation"] = _checked_confirmation(button["confirmation"])
        buttons = state["buttons"]
        overrides = state.get("overrides", {})
        if "replaces" in button:
            matches = [index for index, row in enumerate(buttons) if row["label"] == button["label"]
                       and row["placement"] == "header" and row["action"] == "open_library"]
            if len(matches) != 1:
                raise ValueError("Выбранная кнопка библиотеки в шапке недоступна.")
            index, = matches
            if buttons[index] == button:
                raise ValueError("Эта кнопка уже заменила стандартную.")
            if any(row.get("replaces") == "open-library" for row in buttons):
                raise ValueError("Стандартная кнопка уже заменена другой кнопкой.")
            return _snapshot(state, [*buttons[:index], button, *buttons[index + 1:]], overrides)
        if any(row["placement"] == button["placement"] and row["label"].casefold() == button["label"].casefold()
               for row in buttons):
            raise ValueError("Кнопка с такой надписью уже есть в этом месте.")
        if len(buttons) >= MAX_UI_BUTTONS:
            raise ValueError(f"Можно добавить до {MAX_UI_BUTTONS} кнопок.")
        return _snapshot(state, [*buttons, button], overrides)

    @staticmethod
    def _with_changes(state, changes):
        if isinstance(changes, list) and len(changes) == 1 and isinstance(changes[0], dict) and changes[0].get("op") == "appearance":
            change = changes[0]
            if change.keys() != {"op", "patch"}:
                raise ValueError("Нужны параметры оформления.")
            Draft202012Validator({**APPEARANCE_SCHEMA, "minProperties": 1}).validate(change["patch"])
            after = _snapshot(state, state["buttons"], state.get("overrides", {}))
            after["appearance"] = {**state.get("appearance", {}), **change["patch"]}
            if after["appearance"] == state.get("appearance"):
                raise ValueError("Оформление уже применено.")
            return after, ["Изменить оформление чата"]
        custom = _custom_buttons(state)
        layout = state.get("layout", DEFAULT_LAYOUT)
        Draft202012Validator(ui_edit_changes(list(custom), list(UI_BUILTINS), list(_custom_blocks(layout)))).validate(changes)
        layout, layout_summary = _with_layout_changes(layout, (change for change in changes if change["op"] in LAYOUT_OPS))
        overrides = dict(state.get("overrides", {}))
        additions = []
        summary = []
        targets = set()
        for change in (edit for edit in changes if edit["op"] not in LAYOUT_OPS):
            operation = change["op"]
            if operation == "add":
                button = dict(change["button"])
                label = _checked_label(button["label"])
                if "confirmation" in button:
                    button["confirmation"] = _checked_confirmation(button["confirmation"])
                additions.append({**button, "label": label})
                summary.append(f"Добавить «{label}»")
                continue
            target = change["id"]
            if target in targets:
                raise ValueError("Объедини изменения каждой кнопки в одну операцию.")
            targets.add(target)
            patch = dict(change.get("patch", {}))
            if "label" in patch:
                patch["label"] = _checked_label(patch["label"])
            builtin = target in UI_BUILTINS
            old = {**UI_BUILTINS[target], **overrides.get(target, {})} if builtin else custom[target]
            if builtin:
                overrides[target] = {**overrides.get(target, {}), **({"hidden": True} if operation == "remove" else patch)}
            elif operation == "remove":
                del custom[target]
                if old.get("replaces") == "open-library":
                    overrides["open-library"] = {"hidden": True, **overrides.get("open-library", {})}
            else:
                button = {**old, **patch}
                if button["action"] != "trash_chat":
                    if "confirmation" in patch:
                        raise ValueError("Убери поле confirmation из правки этой кнопки. "
                                         "Оно доступно только для действия trash_chat.")
                    button.pop("confirmation", None)
                elif isinstance(patch.get("confirmation"), dict):
                    previous_confirmation = old.get("confirmation")
                    inherited = previous_confirmation if isinstance(previous_confirmation, dict) else {}
                    button["confirmation"] = {**inherited, **_checked_confirmation(patch["confirmation"])}
                if "replaces" in button and (button["placement"], button["action"], button.get("icon")) != (
                    "header", "open_library", "widgets"
                ):
                    del button["replaces"]
                    overrides["open-library"] = {"hidden": True, **overrides.get("open-library", {})}
                custom[target] = button
            label = patch.get("label", old["label"])
            if operation == "remove":
                summary.append(f"Убрать «{label}»")
            elif label != old["label"]:
                summary.append(f"Переименовать «{old['label']}» в «{label}»")
            else:
                summary.append(f"Изменить «{label}»")

        buttons = [*custom.values(), *additions]
        Draft202012Validator(BUTTONS).validate(buttons)
        if sum(button["placement"] == "history" for button in buttons) > 1:
            raise ValueError("В каждой строке истории можно разместить одну кнопку удаления чата.")
        labels = {(button["placement"], button["label"].casefold()) for button in buttons}
        if len(labels) != len(buttons):
            raise ValueError("В одном месте уже есть кнопка с такой надписью.")
        after = _snapshot(state, buttons, overrides, layout=layout)
        if _screen(state) == _screen(after):
            raise ValueError("Эта правка уже применена.")
        return after, [*summary, *layout_summary]

    def read(self):
        with self.lock:
            state, _, revision = self._read()
            return self._public(state, revision)

    def _check_revision(self, base, revision):
        if base != revision:
            raise RevisionConflict("Код интерфейса уже изменился. Запроси свежий вариант правки.")

    def propose_changes(self, base, changes):
        with self.lock:
            state, before, revision = self._read()
            self._check_revision(base, revision)
            after, summary = self._with_changes(state, changes)
            return {"revision": revision, "changes": changes, "summary": summary, "screen": _screen(after),
                    "diff": _diff(before, after), "file": SOURCE_NAME}

    def _save(self, state):
        content = _source(state).encode("utf-8")
        if len(content) > MAX_UI_STATE_BYTES:
            raise ValueError("Код интерфейса превышает допустимый размер.")
        with NamedTemporaryFile(dir=self.path.parent, prefix=".local-ui-", delete=False) as stream:
            temporary = Path(stream.name)
            try:
                stream.write(content)
                stream.close()
                temporary.replace(self.path)
            finally:
                temporary.unlink(missing_ok=True)
        return self._public(state, sha256(content).hexdigest())

    def apply(self, base, button, reviewed_diff, *, changes=None):
        with self.lock:
            state, before, revision = self._read()
            self._check_revision(base, revision)
            after = self._with_button(state, button) if changes is None else self._with_changes(state, changes)[0]
            if reviewed_diff != _diff(before, after):
                raise RevisionConflict("Подтверждённый код отличается от текущей правки. Запроси свежий вариант.")
            return self._save(after)

    def undo(self, base):
        with self.lock:
            state, _, revision = self._read()
            self._check_revision(base, revision)
            if state["previous"] is None:
                raise ValueError("Последней правки кода для отмены нет.")
            previous = {"buttons": state["previous"], "previous": None}
            if state.get("previous_overrides"):
                previous["overrides"] = state["previous_overrides"]
            if state.get("previous_appearance"):
                previous["appearance"] = state["previous_appearance"]
            if state.get("previous_layout"):
                previous["layout"] = state["previous_layout"]
            return self._save(previous)
