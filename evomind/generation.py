from copy import copy
from os import getenv
from time import monotonic

import torch
import xgrammar
from transformers import GenerationConfig, StoppingCriteria, StoppingCriteriaList, TextStreamer
from xgrammar.contrib.hf import LogitsProcessor

from evomind.protocol import GenerationCancelled, GenerationTimeExceeded


DEFAULT_THINKING_TOKENS = 1024
QUICK_THINKING_TOKENS = 192


def _extend_prompt(input_ids, suffix):
    tokens = torch.cat((input_ids, input_ids.new_tensor([suffix])), dim=-1)
    return {"input_ids": tokens, "attention_mask": torch.ones_like(tokens)}


class _ThinkingStreamer(TextStreamer):
    def __init__(self, tokenizer, emit):
        super().__init__(tokenizer, skip_prompt=True, skip_special_tokens=True, clean_up_tokenization_spaces=False)
        self.emit = emit
        self.markers = {tokenizer.convert_tokens_to_ids(tag) for tag in ("<think>", "</think>")}
        self.buffer = []
        self.last_emit = -1.0

    def put(self, value):
        # Qwen registers these delimiters as regular added tokens.
        if not self.next_tokens_are_prompt and value.numel() == 1 and value.item() in self.markers:
            return
        super().put(value)

    def on_finalized_text(self, text, stream_end=False):
        if text:
            self.buffer.append(text)
        now = monotonic()
        if self.buffer and (stream_end or now - self.last_emit >= 0.1):
            self.emit("".join(self.buffer))
            self.buffer.clear()
            self.last_emit = now


class _StopOnEvent(StoppingCriteria):
    def __init__(self, event):
        self.event = event

    def __call__(self, input_ids, scores, **kwargs):
        return self.event.is_set()


class StructuredQwen:
    def __init__(self, model, tokenizer, *, logits_processor=LogitsProcessor, adapted_decisions=False):
        setting = getenv("EVOMIND_THINKING_TOKENS", str(DEFAULT_THINKING_TOKENS))
        try:
            thinking_tokens = int(setting)
        except ValueError as error:
            raise ValueError("EVOMIND_THINKING_TOKENS должен быть положительным целым числом.") from error
        if thinking_tokens < 1:
            raise ValueError("EVOMIND_THINKING_TOKENS должен быть положительным целым числом.")
        self.model = model
        self.tokenizer = tokenizer
        self.logits_processor = logits_processor
        self.adapted_decisions = adapted_decisions
        self.deadline = None
        self.thinking_deadline = None
        self.cancel_event = None
        self.stopping_criteria = None
        self.eos = tokenizer.eos_token_id
        tokenizer_info = xgrammar.TokenizerInfo.from_huggingface(
            tokenizer, vocab_size=model.config.vocab_size, stop_token_ids=[self.eos]
        )
        self.compiler = xgrammar.GrammarCompiler(tokenizer_info)
        self.generation = GenerationConfig(
            do_sample=False, num_beams=1, num_return_sequences=1, max_new_tokens=850,
            use_cache=True, eos_token_id=self.eos, pad_token_id=tokenizer.pad_token_id,
        )
        self.thinking_start = tokenizer.encode("<think>\n", add_special_tokens=False)
        self.thinking_end = tokenizer.encode("</think>\n\n", add_special_tokens=False)
        self.thinking = GenerationConfig(
            do_sample=True, temperature=0.6, top_p=0.95, top_k=20, max_new_tokens=thinking_tokens,
            use_cache=True, eos_token_id=[self.thinking_end[0], self.eos, tokenizer.pad_token_id],
            pad_token_id=tokenizer.pad_token_id,
        )
        self.quick_thinking = copy(self.thinking)
        self.quick_thinking.max_new_tokens = min(thinking_tokens, QUICK_THINKING_TOKENS)

    def with_budget(self, gpu_seconds):
        scoped = copy(self)
        now = monotonic()
        usable_seconds = max(0, gpu_seconds - 3)
        scoped.deadline = now + usable_seconds
        scoped.thinking_deadline = now + usable_seconds * 0.4
        return scoped

    def with_cancellation(self, event):
        scoped = copy(self)
        scoped.cancel_event = event
        scoped.stopping_criteria = StoppingCriteriaList([_StopOnEvent(event)])
        return scoped

    def _check_cancellation(self):
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise GenerationCancelled()

    def _remaining_time(self):
        self._check_cancellation()
        if self.deadline is None:
            return None
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise GenerationTimeExceeded()
        return remaining

    def without_adapter(self, messages, schema):
        with self.model.disable_adapter():
            return self(messages, schema)

    def _decision(self, messages, schema):
        generate = self if self.adapted_decisions else self.without_adapter
        return generate(messages, schema)

    def route(self, messages, schema):
        return self._decision(messages, schema)

    def review_chain(self, messages, schema):
        return self.without_adapter(messages, schema)

    def plan_ui(self, messages, schema):
        return self.without_adapter(messages, schema)

    def write_widget(self, messages, schema):
        scoped = copy(self)
        scoped.generation = copy(self.generation)
        scoped.generation.max_new_tokens = 2400
        return scoped.without_adapter(messages, schema)

    def linked_plan(self, messages, schema):
        return self._decision(messages, schema)

    def choose_pair_tool(self, messages, schema):
        return self._decision(messages, schema)

    def plan_bound_tool(self, messages, schema):
        return self._decision(messages, schema)

    @torch.inference_mode()
    def __call__(self, messages, schema):
        return self._generate_json(self._prompt(messages, enable_thinking=False), schema)

    @torch.inference_mode()
    def reply(self, messages):
        prompt = self._prompt(messages, enable_thinking=False)
        result = self.model.generate(
            **prompt, generation_config=self.generation, use_model_defaults=False,
            max_time=self._remaining_time(), stopping_criteria=self.stopping_criteria,
        )
        self._remaining_time()
        new_tokens = result[0, prompt["input_ids"].shape[1]:].tolist()
        return self.tokenizer.decode(new_tokens, skip_special_tokens=True, clean_up_tokenization_spaces=False).strip()

    def plan(self, messages, schema):
        return self._plan(messages, schema, self.thinking, streamer=None)

    def quick_plan(self, messages, schema):
        return self._plan(messages, schema, self.quick_thinking, streamer=None)

    def stream_plan(self, messages, schema, emit):
        return self._plan(messages, schema, self.thinking, streamer=_ThinkingStreamer(self.tokenizer, emit))

    def stream_quick_plan(self, messages, schema, emit):
        return self._plan(messages, schema, self.quick_thinking, streamer=_ThinkingStreamer(self.tokenizer, emit))

    @torch.inference_mode()
    def _plan(self, messages, schema, thinking, *, streamer):
        self._check_cancellation()
        if self.thinking_deadline is not None and monotonic() >= self.thinking_deadline:
            return self(messages, schema)
        prompt = self._prompt(messages, enable_thinking=True)
        thinking_time = None if self.thinking_deadline is None else self.thinking_deadline - monotonic()
        if thinking_time is not None and thinking_time <= 0:
            return self(messages, schema)
        result = self.model.generate(
            **_extend_prompt(prompt["input_ids"], self.thinking_start),
            generation_config=thinking, use_model_defaults=False, streamer=streamer,
            max_time=thinking_time, stopping_criteria=self.stopping_criteria,
        )
        self._check_cancellation()
        if result[0, -1].item() in thinking.eos_token_id:
            result = result[:, :-1]
        # Close the thinking block even when generation reached the token limit.
        return self._generate_json(_extend_prompt(result, self.thinking_end), schema)

    def _prompt(self, messages, *, enable_thinking):
        return self.tokenizer.apply_chat_template(
            messages, tokenize=True, add_generation_prompt=True, enable_thinking=enable_thinking,
            return_dict=True, return_tensors="pt",
        ).to(self.model.device)

    def _generate_json(self, prompt, schema):
        self._remaining_time()
        grammar = self.compiler.compile_json_schema(schema, any_whitespace=False, separators=(",", ":"))
        offset = prompt["input_ids"].shape[1]
        result = self.model.generate(
            **prompt, generation_config=self.generation, use_model_defaults=False,
            logits_processor=[self.logits_processor(grammar)], max_time=self._remaining_time(),
            stopping_criteria=self.stopping_criteria,
        )
        self._remaining_time()
        tokens = result[0, offset:].tolist()
        if tokens and tokens[-1] == self.eos:
            tokens.pop()
        return self.tokenizer.decode(tokens, clean_up_tokenization_spaces=False)
