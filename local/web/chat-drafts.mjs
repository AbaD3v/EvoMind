const SELECTED_CHAT_KEY = "evomind.selected-chat.v1";
const PENDING_REQUEST_KEY = "evomind.pending-request.v1";
const DRAFT_PREFIX = "evomind.draft.v1/";

export function createChatDrafts(getStorage) {
  const current = new Map();
  function read(key) {
    if (current.has(key)) return current.get(key);
    try {
      return getStorage().getItem(key);
    } catch {
      return null;
    }
  }

  function write(key, value) {
    try {
      const storage = getStorage();
      if (value === null) storage.removeItem(key);
      else storage.setItem(key, value);
      current.delete(key);
    } catch {
      current.set(key, value);
    }
  }

  return {
    selectedChat: () => read(SELECTED_CHAT_KEY),
    selectChat: (chatId) => write(SELECTED_CHAT_KEY, chatId),
    pendingRequestId: () => read(PENDING_REQUEST_KEY),
    rememberRequest: (id) => write(PENDING_REQUEST_KEY, id),
    draftFor: (chatId) => read(DRAFT_PREFIX + chatId) ?? "",
    rememberDraft: (chatId, text) => write(DRAFT_PREFIX + chatId, text || null),
  };
}
