import os
from pathlib import Path

import torch
from huggingface_hub import snapshot_download
from peft import PeftModel
from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig


BASE_REPO = "Qwen/Qwen3-8B"
BASE_REVISION = "b968826d9c46dd6066d109eabc6255188de91218"
ADAPTER_REPO = "AbaD3v/MoonAI8b-qwen3"
ADAPTER_REVISION = "f865d9af79d00ee79d2c4e3ccdc0ebb130711c79"


def download_adapter(token, *extra_files):
    return Path(snapshot_download(
        ADAPTER_REPO, revision=os.getenv("EVOMIND_ADAPTER_REVISION", ADAPTER_REVISION), token=token,
        allow_patterns=["adapter_config.json", "adapter_model.safetensors", *extra_files],
    ))


def load_qwen(adapter, *, base_path=None, tokenizer_path=None):
    options = {"local_files_only": True} if base_path else {"revision": BASE_REVISION}
    tokenizer = AutoTokenizer.from_pretrained(
        tokenizer_path or BASE_REPO, token=False, fix_mistral_regex=False, **options,
    )
    quantization = BitsAndBytesConfig(
        load_in_4bit=True, bnb_4bit_quant_type="nf4", bnb_4bit_use_double_quant=True,
        bnb_4bit_compute_dtype=torch.float16,
    )
    base = AutoModelForCausalLM.from_pretrained(
        base_path or BASE_REPO, token=False, use_safetensors=True, **options,
        quantization_config=quantization, device_map="cuda", dtype=torch.float16, attn_implementation="sdpa",
    )
    model = PeftModel.from_pretrained(
        base, str(adapter), is_trainable=False, torch_device="cpu", local_files_only=True,
    ).eval()
    return model, tokenizer
