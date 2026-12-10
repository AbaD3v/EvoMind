"""Prepare one causal-LM sample per supervised decision using Qwen's native template."""

import argparse
import json
from pathlib import Path
from tempfile import NamedTemporaryFile

from transformers import AutoTokenizer

from evomind.protocol import ACTION_FIELDS, compact


DATA = Path(__file__).resolve().parents[1] / "data" / "pilot"
MODEL = "Qwen/Qwen3-8B"
REVISION = "b968826d9c46dd6066d109eabc6255188de91218"
IGNORE = -100
TERMINAL = {"ANSWER", "ABORT"}
def load_tokenizer():
    return AutoTokenizer.from_pretrained(MODEL, revision=REVISION, trust_remote_code=False)


def validate(messages):
    if len(messages) < 2 or messages[0].get("role") != "user":
        raise ValueError("A trajectory must start with a user request.")
    if not isinstance(messages[0].get("content"), str) or not messages[0]["content"].strip():
        raise ValueError("Missing user request.")
    for index, message in enumerate(messages):
        role = message["role"]
        body = message["content"]
        if role != "assistant" and "train_target" in message:
            raise ValueError("Only assistant turns may carry train_target.")
        if index == 0:
            continue
        if index % 2 == 0:
            previous = messages[index - 1]
            if role != "tool" or not isinstance(body, dict) or body.get("action") != previous["content"]["action"]:
                raise ValueError(f"Observation does not match action at index {index}.")
            if body.get("status") == "tests_failed" and previous["train_target"]:
                raise ValueError("A rejected implementation cannot be an SFT target.")
            continue
        if role != "assistant" or type(message.get("train_target")) is not bool or not isinstance(body, dict):
            raise ValueError(f"Expected a labelled assistant decision at index {index}.")
        action = body.get("action")
        fields = ACTION_FIELDS.get(action)
        if fields is None or set(body) != {"action", *fields}:
            raise ValueError(f"Unexpected fields for {action} at index {index}.")
        if any(type(body[key]) is not kind for key, kind in fields.items()):
            raise ValueError(f"Invalid field type for {action} at index {index}.")
        if (action in TERMINAL) != (index == len(messages) - 1):
            raise ValueError("The trajectory must end with exactly one terminal decision.")
    if messages[-1]["role"] != "assistant" or not any(m.get("train_target") for m in messages):
        raise ValueError("Incomplete trajectory or no SFT targets.")


def encode_decision(tokenizer, history, content):
    # Render the same prefix that inference will provide, including the non-thinking prompt.
    prompt = tokenizer.apply_chat_template(history, tokenize=False, add_generation_prompt=True,
                                           enable_thinking=False)
    answer = {"role": "assistant", "content": content}
    full = tokenizer.apply_chat_template([*history, answer], tokenize=False, enable_thinking=False)
    target = content + tokenizer.eos_token
    if full != prompt + target + "\n":
        raise ValueError("The chat template no longer renders the expected JSON completion.")
    prompt_ids = tokenizer.encode(prompt, add_special_tokens=False)
    ids = tokenizer.encode(prompt + target, add_special_tokens=False)
    if ids[:len(prompt_ids)] != prompt_ids or ids[-1] != tokenizer.eos_token_id:
        raise ValueError("Cannot isolate the target at the generation boundary.")
    labels = [IGNORE] * len(prompt_ids) + ids[len(prompt_ids):]
    return ids, labels


def prepare_case(case, system, tokenizer, max_length):
    validate(case["messages"])
    history = [{"role": "system", "content": system}]
    for index, message in enumerate(case["messages"]):
        role = message["role"]
        body = message["content"]
        content = body if role == "user" else compact(body)
        if message.get("train_target"):
            ids, labels = encode_decision(tokenizer, history, content)
            if len(ids) > max_length:
                raise ValueError(f"{case['id']}[{index}] needs {len(ids)} tokens, limit is {max_length}.")
            yield {"trajectory_id": case["id"], "family": case["family"], "message_index": index,
                   "input_ids": ids, "labels": labels}
        history.append({"role": role, "content": content})


def write_rows(destination, rows):
    destination.parent.mkdir(parents=True, exist_ok=True)
    stream = NamedTemporaryFile(dir=destination.parent, mode="w", encoding="utf-8",
                                newline="\n", delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            for row in rows:
                stream.write(compact(row) + "\n")
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--max-length", type=int, default=2048)
    parser.add_argument("--output", type=Path, help="Write tokenized JSONL (default: validate only).")
    args = parser.parse_args()
    tokenizer = load_tokenizer()
    system = (DATA / "system.txt").read_text(encoding="utf-8").strip()
    rows = []
    for path in sorted(DATA.glob("*.json")):
        case = json.loads(path.read_text(encoding="utf-8"))
        samples = list(prepare_case(case, system, tokenizer, args.max_length))
        print(f"{case['id']}: {len(samples)} targets, max {max(len(s['input_ids']) for s in samples)} tokens")
        rows.extend(samples)
    if not rows:
        raise ValueError("No pilot trajectories found.")
    if args.output:
        write_rows(args.output, rows)
    print(f"Total: {len(rows)} SFT examples.")


if __name__ == "__main__":
    main()
