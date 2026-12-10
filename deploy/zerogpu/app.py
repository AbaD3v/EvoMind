import os
from pathlib import Path
from tempfile import mkdtemp

import spaces
import gradio as gr

from evomind.agent import list_saved_tools
from evomind.generation import StructuredQwen
from space_chat import stream_events, stream_reply
from space_model import download_adapter, load_qwen
from space_state import DB_FILE, EXPORT_FILE, SpaceLibrary


GPU_SECONDS = int(os.getenv("EVOMIND_GPU_SECONDS", "120"))


@spaces.GPU(duration=GPU_SECONDS)
def respond(message):
    yield from stream_reply(message, GENERATE.with_budget(GPU_SECONDS), LIBRARY)


@spaces.GPU(duration=GPU_SECONDS)
def respond_events(message):
    yield from stream_events(message, GENERATE.with_budget(GPU_SECONDS), LIBRARY)


def request_duration(message, gpu_seconds):
    return max(1, min(GPU_SECONDS, int(gpu_seconds)))


@spaces.GPU(duration=request_duration)
def respond_events_budgeted(message, gpu_seconds):
    generate = GENERATE.with_budget(request_duration(message, gpu_seconds))
    yield from stream_events(message, generate, LIBRARY)


@spaces.GPU(duration=GPU_SECONDS)
def respond_to_chat(message, history):
    conversation = [*(history or []), {"role": "user", "content": message}]
    for text in stream_reply(message, GENERATE.with_budget(GPU_SECONDS), LIBRARY):
        yield [*conversation, {"role": "assistant", "content": text}]


def build_demo():
    with gr.Blocks(title="EvoMind") as demo:
        gr.Markdown("# EvoMind")
        chatbot = gr.Chatbot(height=540, label="EvoMind")
        prompt = gr.Textbox(placeholder="Напиши задачу…", label="Сообщение", submit_btn=True)
        gr.ClearButton([chatbot, prompt], value="Очистить чат")

        # Bind GPU functions directly so that ZeroGPU can discover them at startup.
        chat = prompt.submit(
            fn=respond_to_chat, inputs=[prompt, chatbot], outputs=chatbot,
            api_visibility="private", concurrency_id="evomind", concurrency_limit=1,
        )
        chat.then(lambda: "", outputs=prompt, queue=False, api_visibility="private")

        api_trigger = gr.Button(visible=False)
        api_output = gr.Textbox(visible=False)
        api_trigger.click(
            fn=respond, inputs=prompt, outputs=api_output, api_name="respond",
            concurrency_id="evomind", concurrency_limit=1,
        )
        gr.Button(visible=False).click(
            fn=respond_events, inputs=prompt, outputs=gr.JSON(visible=False), api_name="respond_events",
            concurrency_id="evomind", concurrency_limit=1,
        )
        gpu_seconds = gr.Number(value=GPU_SECONDS, precision=0, visible=False)
        gr.Button(visible=False).click(
            fn=respond_events_budgeted, inputs=[prompt, gpu_seconds], outputs=gr.JSON(visible=False),
            api_name="respond_events_budgeted", concurrency_id="evomind", concurrency_limit=1,
        )
        gr.Button(visible=False).click(
            fn=lambda: list_saved_tools(LIBRARY.path), outputs=gr.JSON(visible=False), api_name="list_tools",
            queue=False,
        )
    return demo


def main():
    global GENERATE, LIBRARY
    token = os.getenv("HF_TOKEN") or False
    snapshot = download_adapter(token, DB_FILE, EXPORT_FILE)
    LIBRARY = SpaceLibrary.load(Path(mkdtemp(prefix="evomind-state-")), snapshot,
                                state_repo=os.getenv("EVOMIND_STATE_DATASET"), token=os.getenv("HF_STATE_TOKEN"))

    # ZeroGPU prepares these tensors before Gradio starts and assigns a GPU on each call.
    GENERATE = StructuredQwen(*load_qwen(snapshot))

    demo = build_demo()
    demo.queue(max_size=12).launch(ssr_mode=False, theme=gr.themes.Soft(primary_hue="teal"))


if __name__ == "__main__":
    main()
