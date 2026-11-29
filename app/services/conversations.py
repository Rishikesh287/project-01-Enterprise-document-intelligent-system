"""Conversation routing and history for general and document chat."""
from __future__ import annotations

from pathlib import Path

from fastapi import HTTPException

from app.ai_module.document_chat import DocumentChatService
from app.ai_module.schemas import AskRequest, ChatResponse, SourceHit
from app.config.config import Settings
from app.security import SESSION_RE
from app.services.session_storage import SessionStorage, StoredMessage


class ConversationService:
    def __init__(self, settings: Settings, warehouse: SessionStorage, document_chat: DocumentChatService, graph):
        self.settings = settings
        self.warehouse = warehouse
        self.document_chat = document_chat
        self.document_chat_graph = graph

    def read_document_history(self, sid: str) -> list[StoredMessage]:
        history = self.warehouse.read_history(self.warehouse.path(sid) / "history.json")
        for index, turn in enumerate(history):
            if turn.get("role") == "assistant" and self.document_chat.is_unsupported_answer(turn.get("content", "")):
                turn["sources"] = []
            if turn.get("role") != "user" or turn.get("answer_kind") == "general":
                continue
            if not self.document_chat.is_small_talk(turn.get("content", "")):
                continue
            turn["answer_kind"] = "general"
            if index + 1 < len(history):
                reply = history[index + 1]
                if reply.get("role") == "assistant" and reply.get("conversation_id") == turn.get("conversation_id"):
                    reply.update(answer_kind="general", sources=[])
        return history

    def general_chat_history(self, user: str, conversation_id: str) -> list[StoredMessage]:
        with self.warehouse.general_chat_lock:
            history = self.warehouse.read_history(self.warehouse.general_history_path(user))
        return self._conversation(history, conversation_id)

    def list_conversations(self, user: str, sid: str | None = None) -> list[dict]:
        if sid is None:
            with self.warehouse.general_chat_lock:
                history = self.warehouse.read_history(self.warehouse.general_history_path(user))
        else:
            self.warehouse.owned(sid, user)
            history = self.read_document_history(sid)

        conversations: dict[str, dict] = {}
        for index, turn in enumerate(history):
            conversation_id = turn.get("conversation_id")
            if not isinstance(conversation_id, str) or not SESSION_RE.fullmatch(conversation_id):
                continue
            entry = conversations.setdefault(conversation_id, {
                "conversation_id": conversation_id,
                "title": "New chat",
                "message_count": 0,
                "_last_message_index": index,
            })
            entry["message_count"] += 1
            entry["_last_message_index"] = index
            if turn["role"] == "user" and entry["title"] == "New chat":
                entry["title"] = turn["content"].strip()[:80] or "New chat"
        return [
            {key: value for key, value in entry.items() if not key.startswith("_")}
            for entry in sorted(
                conversations.values(),
                key=lambda item: item["_last_message_index"],
                reverse=True,
            )
        ]

    def get_conversation(
        self, user: str, conversation_id: str, sid: str | None = None,
    ) -> list[StoredMessage]:
        if sid is None:
            history = self.general_chat_history(user, conversation_id)
        else:
            self.warehouse.owned(sid, user)
            history = self._conversation(self.read_document_history(sid), conversation_id)
        if not history:
            raise HTTPException(status_code=404, detail="Conversation not found")
        return history

    def direct_chat(self, data: AskRequest, user: str | None = None) -> ChatResponse:
        if user is None or data.conversation_id is None:
            return self._answer_general_chat(data.question, [])

        with self.warehouse.conversation_locks.hold(("general", user, data.conversation_id)):
            path = self.warehouse.general_history_path(user)
            history = self.general_chat_history(user, data.conversation_id)
            result = self._answer_general_chat(data.question, history)
            with self.warehouse.general_chat_lock:
                self._save_chat_turns(path, self.warehouse.read_history(path), data, result)
        return result

    def _answer_general_chat(self, question: str, history: list[StoredMessage]) -> ChatResponse:
        answer = self.document_chat.general_reply(question, history=history, documents=[])
        if answer is None:
            raise HTTPException(409, "Use Load Dataset or Upload Documents before asking about files.")
        return self._general_chat_response(answer)

    def _general_chat_response(self, answer: str, sid: str | None = None) -> ChatResponse:
        return ChatResponse(
            answer=answer, sources=[], session_id=sid, mode=self.settings.chat_provider, answer_kind="general",
        )

    @staticmethod
    def _conversation(history: list[StoredMessage], conversation_id: str | None) -> list[StoredMessage]:
        return [turn for turn in history if turn.get("conversation_id") == conversation_id]

    def _save_chat_turns(self, path: Path, history: list[StoredMessage], data: AskRequest, result: ChatResponse) -> None:
        turns: list[StoredMessage] = [
            {"role": "user", "content": data.question, "answer_kind": result.answer_kind},
            {
                "role": "assistant", "content": result.answer, "answer_kind": result.answer_kind,
                "sources": [source.model_dump() for source in result.sources],
            },
        ]
        if data.conversation_id is not None:
            for turn in turns:
                turn["conversation_id"] = data.conversation_id
        self.warehouse.write_json(path, (history + turns)[-40:])

    def chat(self, sid: str, user: str, data: AskRequest) -> ChatResponse:
        with self.warehouse.conversation_locks.hold(("document", sid, data.conversation_id)):
            with self.warehouse.lock:
                manifest = self.warehouse.owned(sid, user)
                conversation = self._conversation(self.read_document_history(sid), data.conversation_id)
            path = self.warehouse.path(sid) / "history.json"
            answer = self.document_chat.general_reply(
                data.question, conversation, [doc["name"] for doc in manifest["documents"]],
            )
            if answer is not None:
                result = self._general_chat_response(answer, sid)
            else:
                document_history = [turn for turn in conversation if turn.get("answer_kind") != "general"]
                state = self.document_chat_graph.invoke({
                    "session_id": sid,
                    "user": user,
                    "question": data.question,
                    "history": document_history,
                    "top_k": data.top_k,
                })
                result = ChatResponse(
                    answer=state["answer"],
                    sources=[
                        SourceHit(
                            document=hit["document"], page=hit["page"],
                            score=hit["score"], excerpt=hit["text"][:350],
                        )
                        for hit in state["cited_hits"]
                    ],
                    session_id=sid,
                    mode=self.settings.chat_provider,
                )
            with self.warehouse.lock:
                if self.warehouse.owned(sid, user) != manifest:
                    raise HTTPException(409, "The knowledge base changed during this reply. Send your question again.")
                self._save_chat_turns(path, self.read_document_history(sid), data, result)
        return result
