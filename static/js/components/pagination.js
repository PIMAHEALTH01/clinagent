const PaginationComponent = {
  loadPreviousPage(messageId) {
    const msg = messageStore.getMessage(messageId);
    console.log("PaginationComponent.loadPreviousPage msg:", msg);
    if (!msg || msg.currentPage <= 1) return;

    document.dispatchEvent(new CustomEvent("chat:loadPage", {
      detail:{messageId: messageId, page: msg.currentPage - 1}
    }));
    // chat.loadPage(messageId, msg.currentPage);
  },

  loadNextPage(messageId) {
    const msg = messageStore.getMessage(messageId);
    console.log("PaginationComponent.loadNextPage msg:", msg);
    if ( !msg || msg.currentPage >= msg.pages) return;

    document.dispatchEvent(new CustomEvent("chat:loadPage", {
      detail:{messageId: messageId, page: msg.currentPage + 1}
    }));
    // chat.loadPage(messageId, msg.currentPage + 1);
  },
};
