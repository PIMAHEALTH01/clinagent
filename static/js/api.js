const API = {
  async createConversation(title = "New Conversation") {
    const response = await fetch(Config.getApiUrl("/conversations"), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ title }),
    });
    if (!response.ok) throw new Error("Failed to create conversation");
    return response.json();
  },

  async getConversations() {
    const response = await fetch(Config.getApiUrl("/conversations"));
    if (!response.ok) throw new Error("Failed to get conversations");
    return response.json();
  },

  async updateConversation(id, updates) {
    const response = await fetch(Config.getApiUrl(`/conversations/${id}`), {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(updates),
    });
    if (!response.ok) throw new Error("Failed to update conversation");
    return response.json();
  },

  async deleteConversation(id) {
    const response = await fetch(Config.getApiUrl(`/conversations/${id}`), {
      method: "DELETE",
    });
    if (!response.ok) throw new Error("Failed to delete conversation");
  },

  async getMessages(conversationId) {
    const response = await fetch(
      Config.getApiUrl(`/conversations/${conversationId}/messages`),
    );
    if (!response.ok) throw new Error("Failed to get messages");
    return response.json();
  },

  async sendMessage(conversationId, content) {
    const response = await fetch(
      Config.getApiUrl(`/conversations/${conversationId}/messages`),
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ content, role: "user" }),
      },
    );
    if (!response.ok) throw new Error("Failed to send message");
    return response.json();
  },

  async getAssistantResponse(conversationId, message) {
    try {
      const response = await fetch(Config.getApiUrl(`/research/chat`), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ message, role: "user", conversation_id: String(conversationId) }),
      });

      if (!response.ok) {
        const errorText = await response.text();
        let errorMessage = `Request failed: ${response.status}`;
        let requestId = response.headers.get("X-Request-ID");
        try {
          const errorData = JSON.parse(errorText);
          if (typeof errorData.error === "string") {
            errorMessage = errorData.error;
          }
          requestId = errorData.request_id || requestId;
        } catch {
          // Keep the status-based message for non-JSON error responses.
        }
        console.error("Server error:", response.status, errorMessage, requestId);
        throw new Error(
          `${errorMessage}${requestId ? ` (Request ID: ${requestId})` : ""}`,
        );
      }

      return await response.json();
    } catch (err) {
      console.error("Fetch failed:", err);
      throw err;
    }
  },

  async getResearchStatus(conversationId, runId) {
    const query = new URLSearchParams({ conversation_id: String(conversationId) });
    const response = await fetch(
      Config.getApiUrl(`/research/${encodeURIComponent(runId)}/status?${query}`),
    );
    if (!response.ok) throw new Error("Could not retrieve research status.");
    return response.json();
  },

  //http://127.0.0.1:5000/job_status?job_id=query:729204d47061f731
  async getMessageStatus(queryId) {
    const response = await fetch(
      Config.getApiUrl(`/job_status?job_id=${queryId}`),
    );
    if (!response.ok) throw new Error("Failed to get message status");
    return response.json();
  },

  //http://127.0.0.1:5000/final_summary?job_id=query:729204d47061f731
  async getFinalSummary(queryId) {
    const response = await fetch(
      Config.getApiUrl(`/final_summary?job_id=${queryId}`),
    );
    if (!response.ok) throw new Error("Failed to get final summary");
    return response.json();
  },

  // http://127.0.0.1:5000/chunk_page/query:a6565ddab537dc81?page=1
  async getChunkPage(queryId, page = 1) {
    const response = await fetch(
      Config.getApiUrl(`/chunk_page/${queryId}?page=${page}`),
    );
    if (!response.ok)
      throw new Error(`Failed to get chunk ${page} for ${queryId}`);
    return response.json();
  },

  async getUserPreferences() {
    const response = await fetch(Config.getApiUrl("/preferences"));
    if (!response.ok) throw new Error("Failed to get preferences");
    return response.json();
  },

  async updateUserPreferences(preferences) {
    const response = await fetch(Config.getApiUrl("/preferences"), {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(preferences),
    });
    if (!response.ok) throw new Error("Failed to update preferences");
    return response.json();
  },
};
