import unittest
from unittest.mock import Mock

import torch

from deploy.guest_chat import chat_input
from evomind.catalog import direct_messages
from evomind.generation import StructuredQwen


class GuestReplyTests(unittest.TestCase):
    def test_decodes_only_new_tokens_and_passes_chat_history_without_a_json_schema(self):
        qwen = StructuredQwen.__new__(StructuredQwen)
        qwen.model = Mock()
        qwen.tokenizer = Mock()
        qwen.generation = object()
        qwen.model.device = "cpu"
        qwen.deadline = qwen.cancel_event = qwen.stopping_criteria = None
        prompt = {"input_ids": torch.tensor([[11, 12, 13]])}
        qwen.tokenizer.apply_chat_template.return_value.to.return_value = prompt
        qwen.model.generate.return_value = torch.tensor([[11, 12, 13, 27, 28, 2]])
        qwen.tokenizer.decode.return_value = "  Лунная пенка\n"
        submitted = chat_input({"message": "Дай название для кофейни.",
                                 "history": [{"question": "Где она?", "answer": "На Луне."}]})
        messages = direct_messages(submitted["message"], submitted["previous_turn"])
        self.assertEqual(qwen.reply(messages), "Лунная пенка")
        self.assertEqual([m["role"] for m in messages], ["system", "user", "assistant", "user"])
        self.assertNotIn("поле text", messages[0]["content"])
        self.assertEqual(qwen.tokenizer.apply_chat_template.call_args.args[0], messages)
        self.assertNotIn("logits_processor", qwen.model.generate.call_args.kwargs)
        qwen.tokenizer.decode.assert_called_once_with([27, 28, 2], skip_special_tokens=True,
                                                       clean_up_tokenization_spaces=False)
