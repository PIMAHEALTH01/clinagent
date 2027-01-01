const ChatComponent = {
  create(conversation, user) {
    const chatView = document.createElement("div");
    chatView.className = "chat-view";

    let messages = [];
    let isStreaming = false;
    let currentStreamingMessageId = null;
    let chatListenerAttached = false;

    const loadMessages = async () => {
      try {
        // // const data = await API.getMessages(conversation.id);
        // messages = conversation.messages || [];
        messages = messageStore
          .getAllMessages()
          .filter((m) => m.conversation_id === conversation.id);
        render();
        scrollToBottom();
      } catch (error) {
        console.error("Error loading messages:", error);
      }
    };

    const handleSendMessage = async (content) => {
      if (!content.trim() || isStreaming) return;

      try {
        const userMessage = {
          id:
            typeof crypto !== "undefined" && crypto.randomUUID
              ? crypto.randomUUID()
              : Date.now() + "-" + Math.random().toString(36).slice(2),
          role: "user",
          content: content,
          isStreaming: false,
          conversation_id: conversation.id,
        };

        messageStore.addMessage(userMessage);
        render();
        scrollToBottom();

        const assistantMessage = {
          id:
            typeof crypto !== "undefined" && crypto.randomUUID
              ? crypto.randomUUID()
              : Date.now() + "-" + Math.random().toString(36).slice(2),
          role: "system",
          content: "",
          isStreaming: true,
          conversation_id: conversation.id,
          // pagination
          pages: 0,
          currentPage: 1,

          // chunk cache
          chunks: {},

          // job info
          jobId: null,
          originalPrompt: content,
          metadata: { isFetching: true },
          processingMessage: null,
        };
        // console.log("Assistant Message:", assistantMessage);

        // messages.push(assistantMessage);
        messageStore.addMessage(assistantMessage);
        currentStreamingMessageId = assistantMessage.id;
        isStreaming = true;
        render();
        // The research status endpoint supplies actual progress, not simulated status.
        scrollToBottom();

        const msg = messageStore.getMessage(currentStreamingMessageId);

        const responseData = await API.getAssistantResponse(
          conversation.id,
          userMessage,
        );
        msg.jobId = responseData.run_id || null;
        if (!msg.isStreaming) return;
        if (responseData.status === "done") {
          finishResearchMessage(msg, responseData.reply);
        } else if (responseData.status === "queued" && msg.jobId) {
          msg.processingMessage = responseData.reply;
          render();
          await pollResearch(msg);
        } else {
          throw new Error("Unexpected research response.");
        }
      } catch (error) {
        handleStreamingFailure(
          currentStreamingMessageId,
          error || "No response from assistant.",
        );
        console.log(`[ChatRoom Error] ${error}`);
      }
    };

    const finishResearchMessage = (msg, content) => {
      msg.content = content;
      msg.isStreaming = false;
      msg.metadata.isFetching = false;
      msg.processingMessage = null;
      isStreaming = false;
      currentStreamingMessageId = null;
      this.stopSearchIndicator(msg.id);
      render();
      scrollToBottom();
    };

    const pollResearch = async (msg) => {
      // Sequential polling: never overlap requests. Research continues server-side
      // if the page closes or this client-side deadline is reached.
      const deadline = Date.now() + 5 * 60 * 1000;
      while (Date.now() < deadline && msg.isStreaming) {
        const state = await API.getResearchStatus(conversation.id, msg.jobId);
        if (!msg.isStreaming) return;
        if (state.status === "needs_clarification") {
          finishResearchMessage(
            msg,
            state.clarification +
              "\n\nReply to clarify, or type **skip clarification**.",
          );
          return;
        }
        if (state.status === "failed") {
          finishResearchMessage(
            msg,
            state.error + "\n\nType **show audit** for the saved status.",
          );
          return;
        }
        if (state.status === "complete" || state.status === "partial") {
          const counts = state.counts || {};
          finishResearchMessage(
            msg,
            `Research ${state.status === "partial" ? "completed with limitations" : "complete"}. ` +
              `${counts.record_supported || 0} record-supported candidates; ${counts.needs_review || 0} require review; ` +
              `${counts.excluded_by_record || 0} excluded.\n\n` +
              (state.preview ? state.preview + "\n\n" : "") +
              "Type **final result** to read the evidence report, or **show audit** to download the complete snapshot.",
          );
          return;
        }
        const progress = state.progress || {};
        msg.processingMessage =
          state.status === "verifying" && progress.total != null
            ? `Verifying ${progress.verified || 0} of ${progress.total} records…`
            : `Research: ${state.status}…`;
        render();
        await this.sleep(1200);
      }
      if (msg.isStreaming) {
        finishResearchMessage(
          msg,
          "Research may still be running. Type **research status** or **final result** to check.",
        );
      }
    };

    const simulateStreaming = async (messageId, responseText) => {
      const words = responseText.split(" ");
      let accumulated = "";

      for (let i = 0; i < words.length; i++) {
        if (!isStreaming) break;

        accumulated += words[i] + " ";

        const messageIndex = messages.findIndex((m) => m.id === messageId);
        if (messageIndex !== -1) {
          messages[messageIndex].content = accumulated.trim();
          updateMessageDisplay(messageId, accumulated.trim());
        }

        await this.sleep(30 + Math.random() * 30);
      }

      if (isStreaming) {
        isStreaming = false;
        currentStreamingMessageId = null;
        render();
        scrollToBottom();
      }
    };

    const handleStreamingFailure = (messageId, error) => {
      console.error("Streaming failed:", error);

      const msg = messageStore.getMessage(messageId);

      if (!msg || !msg.isStreaming) return;

      msg.content = `
        ⚠️ **Something went wrong**

        The request failed while generating a response.

        - **Error:** ${error?.message || error || "Unknown error"}
        - **Time:** ${new Date().toLocaleString()}

        Please try again.
          `;

      msg.isStreaming = false;
      msg.metadata.isFetching = false;
      msg.processingMessage = null;

      // global state
      isStreaming = false;
      currentStreamingMessageId = null;

      // UI cleanup
      this.stopSearchIndicator(messageId);
      render();
      scrollToBottom();
    };

    const stopStreaming = () => {
      if (isStreaming && currentStreamingMessageId) {
        const pending = messageStore.getMessage(currentStreamingMessageId);
        if (pending)
          finishResearchMessage(
            pending,
            "Stopped waiting. Research continues server-side; type **research status** to check.",
          );
      }
    };

    const updateMessageDisplay = (messageId, content) => {
      const messageEl = chatView.querySelector(
        `[data-message-id="${messageId}"] .message-content`,
      );
      if (messageEl) {
        messageEl.innerHTML = MarkdownParser.parse(content);
      }
    };

    /**
     * Poll for available pages for a given message/job at intervals
     * and set the pages count of the current message
     * @param {string} messageId
     * @param {string} jobId
     */
    const pollForPages = async (messageId, jobId) => {
      let lastPages = 0;
      try {
        const interval = setInterval(async () => {
          if (!this.isNetworkAvailable()) {
            clearInterval(interval);
            handleStreamingFailure(messageId, new Error("Network unavailable"));
            return;
          }
          try {
            const response = await this.checkChunkStatus(jobId, 40, 500);
            const pagesAvailable = response.completed_chunks.length;

            // const idx = this.getMessageIndex(messageId, messages);

            if (response.status === "done" || response.status === "error") {
              clearInterval(interval);
              return;
            }

            const msg = messageStore.getMessage(messageId);
            if (pagesAvailable > lastPages) {
              msg.pages = pagesAvailable;
              lastPages = pagesAvailable;

              // 🔥 FIRST PAGE ARRIVED
              if (msg.currentPage === 1 && !msg.chunks[1]) {
                await loadPage(messageId, response.completed_chunks[0]);
              }
              render(); // enables Next button immediately
            }
          } catch (error) {
            clearInterval(interval);
            handleStreamingFailure(messageId, error);
          }
        }, 1500);
      } catch (error) {
        handleStreamingFailure(messageId, error);
      }
    };

    const loadPage = async (messageId, page) => {
      console.log(`Loading page ${page} for message ID: ${messageId}`);

      const msg = messageStore.getMessage(messageId);
      if (!msg) return;

      console.log(`loadpage page number: ${page}, msg.pages: ${msg.pages}`);
      if (page < 1 || page > msg.pages) return;

      // Cached → instant
      if (msg.chunks[page]) {
        msg.currentPage = page;
        msg.content = msg.chunks[page];
        render();
        scrollToBottom();
        return;
      }

      try {
        msg.metadata.isFetching = true;

        const chunk = await this.handleChunkPage(
          msg.jobId,
          page,
          msg.originalPrompt,
        );

        msg.chunks[page] = chunk;
        msg.currentPage = page;
        msg.content = chunk;

        console.log(
          `Loaded page ${page} for message: ${JSON.stringify(msg).slice(0, 100)}`,
        );

        // This page load completes streaming
        msg.isStreaming = false;
        msg.metadata.isFetching = false;

        isStreaming = false;
        currentStreamingMessageId = null;

        this.stopSearchIndicator();
        render();
        scrollToBottom();
      } catch (err) {
        handleStreamingFailure(messageId, err);
      }
    };

    // listen to pagination events
    chatView.addEventListener("click", (e) => {
      const btn = e.target.closest(".pagination-btn");
      if (!btn) return;

      const container = btn.closest(".pagination-controls");
      if (!container) return;

      const messageId = container.dataset.messageId;
      const action = btn.dataset.action;

      const msg = messageStore.getMessage(messageId);
      if (!msg) return;

      const page =
        action === "next" ? msg.currentPage + 1 : msg.currentPage - 1;

      document.dispatchEvent(
        new CustomEvent("chat:loadPage", {
          detail: { messageId, page },
        }),
      );
    });

    if (!chatListenerAttached) {
      document.addEventListener("chat:loadPage", (e) => {
        const { messageId, page } = e.detail;
        loadPage(messageId, page);
      });
      chatListenerAttached = true;
    }

    const scrollToBottom = () => {
      setTimeout(() => {
        const messagesContainer = chatView.querySelector(".messages-container");
        if (messagesContainer) {
          messagesContainer.scrollTop = messagesContainer.scrollHeight;
        }
      }, 100);
    };

    const renderMessage = (message) => {
      const isUser = message.role === "user";
      const isSystem =
        message.role === "system" || message.role === "assistant";
      const isFetching = message.metadata?.isFetching;

      if (message.metadata && message.metadata.tool_call) {
        return this.renderToolCallMessage(message);
      }

      return `
        <div class="message ${
          isUser
            ? "user-message"
            : isSystem
              ? "system-message"
              : "assistant-message"
        }" data-message-id="${message.id}">
          ${
            !isUser
              ? `
            <div class="message-avatar">
              <svg width="24" height="24" viewBox="0 0 24 24" fill="currentColor">
                <circle cx="12" cy="12" r="10"/>
                <path d="M12 6v6l4 2" stroke="white" stroke-width="2" stroke-linecap="round"/>
              </svg>
            </div>
          `
              : ""
          }
          <div class="message-bubble">
          ${
            !isUser && isFetching
              ? `<div id="search-status-${message.id}" class="search-status">
                <span id="search-text-${message.id}">
                  ${
                    MarkdownParser.parse(message.processingMessage) ||
                    "Searching"
                  }
                </span>
                <span id="search-dots-${message.id}"></span>
              </div>`
              : `<div class="message-content" id="content-${message.id}">
                ${MarkdownParser.parse(message.content)}

                ${
                  message.pages > 1 && message.content
                    ? `
                <div class="pagination-controls"
                    data-message-id="${message.id}">
                  <button class="pagination-btn"
                          data-action="prev"
                          ${message.currentPage <= 1 ? "disabled" : ""}>
                    ⬅ Previous
                  </button>

                  <span>Page ${message.currentPage} of ${message.pages}</span>

                  <button class="pagination-btn"
                          data-action="next"
                          ${
                            message.currentPage >= message.pages
                              ? "disabled"
                              : ""
                          }>
                    Next ➡
                  </button>
                </div>
              `
                    : ""
                }
              </div>`
          }
            
            ${
              !isUser && !message.isStreaming && !isFetching
                ? `
              <div class="message-actions">
                <button class="action-btn" title="Copy" onclick="ChatComponent.copyMessage(this)">
                  <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                    <rect x="9" y="9" width="13" height="13" rx="2" ry="2"/>
                    <path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/>
                  </svg>
                </button>
              </div>
            `
                : ""
            }
          </div>
        </div>
      `;
    };

    const render = () => {
      messages = messageStore
        .getAllMessages()
        .filter((m) => m.conversation_id === conversation.id);
      chatView.innerHTML = `
        <div class="chat-header">
          <button class="mobile-menu-btn" id="mobile-menu-btn">
            <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <line x1="3" y1="12" x2="21" y2="12"/>
              <line x1="3" y1="6" x2="21" y2="6"/>
              <line x1="3" y1="18" x2="21" y2="18"/>
            </svg>
          </button>
          <h2>${this.escapeHtml(conversation.title)}</h2>
        </div>

        <div class="messages-container" id="messages-container">
          ${
            messages.length === 0
              ? `
            <div class="welcome-message">
          <h1>What would you like to research today?</h1>
          <p>
            I help you explore and summarize clinical trials from ClinicalTrials.gov —
            fast, clear, and research-focused.
          </p>

          <ul class="examples">
            <li>Are there breast cancer trials without chemotherapy?</li>
            <li>Recruiting melanoma trials in the U.S.</li>
            <li>Phase 2 diabetes studies</li>
            <li>Observational cancer studies in Japan</li>
          </ul>

          <small>
            Research use only • Not medical advice
          </small>
          </div>
          `
              : ""
          }

          ${messages.map((m) => renderMessage(m)).join("")}

          ${
            isStreaming
              ? `
            <div class="thinking-indicator">
              <div class="thinking-dots">
                <span></span>
                <span></span>
                <span></span>
              </div>
            </div>
          `
              : ""
          }
        </div>

        <div class="input-container">
          ${
            isStreaming
              ? `
            <button class="stop-btn" id="stop-btn">
              <svg width="20" height="20" viewBox="0 0 24 24" fill="currentColor">
                <rect x="6" y="6" width="12" height="12" rx="2"/>
              </svg>
              Stop waiting
            </button>
          `
              : ""
          }
          <div class="input-wrapper">
            <textarea
              class="message-input"
              id="message-input"
              placeholder="Ask about public clinical trials (no personal health information)..."
              rows="1"
            ></textarea>
            <button class="send-btn" id="send-btn" ${
              isStreaming ? "disabled" : ""
            }>
              <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                <line x1="22" y1="2" x2="11" y2="13"/>
                <polygon points="22 2 15 22 11 13 2 9 22 2"/>
              </svg>
            </button>
          </div>
        </div>

        <button class="scroll-to-bottom" id="scroll-to-bottom">
          <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <path d="M12 5v14M19 12l-7 7-7-7"/>
          </svg>
        </button>
      `;
      const input = chatView.querySelector("#message-input");
      const sendBtn = chatView.querySelector("#send-btn");
      const stopBtn = chatView.querySelector("#stop-btn");
      const scrollBtn = chatView.querySelector("#scroll-to-bottom");
      const mobileMenuBtn = chatView.querySelector("#mobile-menu-btn");
      input.addEventListener("input", () => {
        input.style.height = "auto";
        input.style.height = Math.min(input.scrollHeight, 200) + "px";
      });

      input.addEventListener("keydown", (e) => {
        if (e.key === "Enter" && !e.shiftKey) {
          e.preventDefault();
          handleSendMessage(input.value);
          input.value = "";
          input.style.height = "auto";
        }
      });

      sendBtn.addEventListener("click", () => {
        handleSendMessage(input.value);
        input.value = "";
        input.style.height = "auto";
      });

      if (stopBtn) {
        stopBtn.addEventListener("click", stopStreaming);
      }

      if (scrollBtn) {
        scrollBtn.addEventListener("click", scrollToBottom);
        const messagesContainer = chatView.querySelector("#messages-container");
        messagesContainer.addEventListener("scroll", () => {
          const isNearBottom =
            messagesContainer.scrollHeight -
              messagesContainer.scrollTop -
              messagesContainer.clientHeight <
            100;
          scrollBtn.style.display = isNearBottom ? "none" : "flex";
        });
      }

      if (mobileMenuBtn) {
        mobileMenuBtn.addEventListener("click", () => {
          const sidebar = document.getElementById("sidebar");
          if (sidebar) {
            sidebar.classList.toggle("mobile-open");
          }
        });
      }
    };

    loadMessages();

    return chatView;
  },

  renderToolCallMessage(message) {
    return `
      <div class="tool-call-message" data-message-id="${message.id}">
        <div class="tool-call-header">
          <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 7.94l-6.91 6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94l-3.76 3.76z"/>
          </svg>
          <span>Tool: ${message.metadata.tool_name || "Unknown Tool"}</span>
        </div>
        <div class="tool-call-content">
          ${MarkdownParser.parse(message.content)}
        </div>
      </div>
    `;
  },

  dotInterval: null,
  messageInterval: null,

  statusMessages: [
    "Searching database",
    "Fetching clinical trials",
    "Extracting interventions and phase",
    "Filtering studies",
    "Analyzing trial objective",
    "Analyzing results",
    "Preparing final summary",
  ],

  startSearchIndicator(currentMessageId) {
    if (!currentMessageId) return;

    const statusEl = document.getElementById(
      `search-status-${currentMessageId}`,
    );
    const textEl = document.getElementById(`search-text-${currentMessageId}`);
    const dotsEl = document.getElementById(`search-dots-${currentMessageId}`);

    if (!statusEl) return;

    statusEl.classList.remove("hidden");
    textEl.textContent = this.statusMessages[0];
    dotsEl.textContent = "";

    let dotCount = 0;
    this.dotInterval = setInterval(() => {
      dotCount = (dotCount + 1) % 4;
      dotsEl.textContent = ".".repeat(dotCount);
    }, 450);

    let messageIndex = 1;
    this.messageInterval = setInterval(() => {
      if (messageIndex < this.statusMessages.length) {
        textEl.textContent = this.statusMessages[messageIndex];
        messageIndex++;
      } else {
        messageIndex = 0;
        textEl.textContent = this.statusMessages[messageIndex];
      }
    }, 2500);
  },

  stopSearchIndicator(messageId) {
    clearInterval(this.dotInterval);
    clearInterval(this.messageInterval);

    const statusEl = document.getElementById(`search-status-${messageId}`);
    if (statusEl) {
      statusEl.classList.add("hidden");
    }
  },

  generateEmptyChunkMessage(userMessage, currentPage) {
    const now = new Date().toLocaleString();

    return `
    💬 **Nothing to show on this page**

    This part of your request didn’t return any results, but processing is continuing.

    - **Request:** "${userMessage}"
    - **Page:** ${currentPage}
    - **Status:** Completed (no content)
    - **Time:** ${now}

    ➡️ Please move to the next page to continue.
    `;
  },

  generateProcessingMessage(userMessage, responseMessage) {
    const now = new Date().toLocaleString();
    return `
    💬 **Working on your request**

    I’m processing your question to provide the most accurate response.

    - **Request:** "${userMessage}"
    - **Status:** In progress ${responseMessage.toLowerCase()}
    - **Time:** ${now}

    Please wait a moment…
    `;
  },

  generateResponse(userMessage) {
    const lowerMessage = userMessage.toLowerCase();
    const now = new Date().toLocaleString();

    // TOOL / DATA-DRIVEN QUERIES (Clinical trials, APIs, searches)
    if (
      lowerMessage.includes("trial") ||
      lowerMessage.includes("study") ||
      lowerMessage.includes("research") ||
      lowerMessage.includes("api") ||
      lowerMessage.includes("tool")
    ) {
      return `
      🔎 **Search in progress**

      Your request is being processed using our clinical trials search tools.

      - **Query:** "${userMessage}"
      - **Status:** Fetching and summarizing studies
      - **Started:** ${now}

      This may take a few moments, especially if multiple studies are found.
      You’ll see results appear shortly.

      ⏳ Please hold on…
      `;
    }

    // GENERAL FALLBACK
    return `
    ⚠️ **No matching results found**

    My apologies your request didn't return any matching data.

    - **Query:** "${userMessage}"
    - **Status:** No results available
    - **Checked:** ${now}

    👉 You may want to:
    - Rephrase your question
    - Use more general keywords
    - Try a different approach or topic

    I'm happy to help you refine your request.
    `;
  },

  escapeHtml(text) {
    const div = document.createElement("div");
    div.textContent = text;
    return div.innerHTML;
  },

  copyMessage(button) {
    const messageContent = button
      .closest(".message-bubble")
      .querySelector(".message-content");

    const text = messageContent.innerText;
    navigator.clipboard.writeText(text).then(() => {
      button.innerHTML = "✓";
      setTimeout(() => {
        button.innerHTML =
          '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="9" y="9" width="13" height="13" rx="2" ry="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>';
      }, 2000);
    });
  },

  sleep(ms) {
    return new Promise((resolve) => setTimeout(resolve, ms));
  },

  async pollJobStatus(jobId, maxRetries = 40, interval = 2000) {
    let attempts = 0;

    while (attempts < maxRetries) {
      attempts++;
      try {
        const finalStatus = await API.getMessageStatus(jobId);
        console.log(`status: ${JSON.stringify(finalStatus)}`);

        if (finalStatus.status === "done") {
          return finalStatus;
        }
        if (finalStatus.status === "error") {
          throw new Error(
            `${finalStatus.status}: message:${finalStatus?.message}` ||
              "job failed",
          );
        }
      } catch (err) {
        console.error("polling error:", err);
        throw err;
      }

      await this.sleep(interval);
    }
    throw new Error("polling timed out");
  },

  async checkChunkStatus(jobId) {
    const response = await API.getMessageStatus(jobId);
    console.log(`check some job status: ${JSON.stringify(response)}`);

    if (response.status === "error") {
      throw new Error(response.message);
    }

    return response;
  },

  // async checkChunkStatus(jobId, maxRetries = 40, interval = 2000) {
  //   let attempts = 0;
  //   while (attempts < maxRetries) {
  //     attempts++;
  //     try {
  //       response = await API.getMessageStatus(jobId);
  //       console.log(`check some job status: ${JSON.stringify(response)}`);

  //       if (response.status === "error") {
  //         throw new Error(
  //           `${jobId} ${response.status}: message:${response?.message}` ||
  //             "job failed",
  //         );
  //       }

  //       if (response.completed_chunks.length > 0) {
  //         return response;
  //       }
  //     } catch (err) {
  //       console.error("some job status:", err);
  //       throw err;
  //     }
  //     await this.sleep(interval);
  //   }
  //   throw new Error("Some job status timed out without any completed chunk");
  // },

  async handleChunkPage(jobId, page, userMessage) {
    try {
      const response = await API.getChunkPage(jobId, page);
      console.log(`chunkData: ${JSON.stringify(response).slice(0, 10)}`);
      if (response.chunk_summary) {
        return response.chunk_summary;
      } else {
        return this.generateEmptyChunkMessage(userMessage, page);
      }
    } catch (err) {
      console.error("handleChunkPage error:", err);
      throw err;
    }
  },

  getMessageIndex(messageId, messages) {
    return messages.findIndex((m) => m.id === messageId);
  },

  isNetworkAvailable() {
    return navigator.onLine !== false;
  },
};
