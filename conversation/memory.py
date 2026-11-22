from abc import ABC, abstractmethod
from typing import Dict, List, Optional


class ConversationMemory(ABC):
    """Abstract interface for storing and retrieving conversation history with ownership tracking."""

    @abstractmethod
    def add_message(
        self,
        conversation_id: str,
        role: str,
        content: str,
        user_id: Optional[str] = None,
    ) -> None:
        """Appends a message to the conversation and optionally binds the owner user_id."""
        pass

    @abstractmethod
    def get_history(self, conversation_id: str, limit: Optional[int] = None) -> List[Dict[str, str]]:
        """Retrieves history for a conversation."""
        pass

    @abstractmethod
    def clear(self, conversation_id: str) -> None:
        """Deletes history for a conversation."""
        pass

    @abstractmethod
    def list_conversations(self) -> List[str]:
        """Lists active conversation IDs."""
        pass

    def bind_owner(self, conversation_id: str, user_id: str) -> bool:
        """Binds a conversation to an owner user_id if unowned, or verifies matching ownership."""
        return True

    def get_owner(self, conversation_id: str) -> Optional[str]:
        """Returns the owner user_id of a conversation if known."""
        return None
