// Package grok is a minimal, dependency-free client for the x.ai Grok API.
// There's no official Go SDK, and the API is OpenAI-compatible, so this
// talks to https://api.x.ai/v1/chat/completions directly over net/http.
package grok

import (
	"bufio"
	"bytes"
	"encoding/json"
	"fmt"
	"net/http"
	"os"
	"strings"
	"time"
)

type Client struct {
	APIKey  string
	BaseURL string
	Model   string
	HTTP    *http.Client
}

// NewClientFromEnv reads XAI_API_KEY, XAI_BASE_URL, XAI_MODEL from the
// environment (see .env.example / scripts/env.sh at the repo root).
func NewClientFromEnv() (*Client, error) {
	key := os.Getenv("XAI_API_KEY")
	if key == "" {
		return nil, fmt.Errorf("XAI_API_KEY is not set (source scripts/env.sh after filling in .env)")
	}
	base := os.Getenv("XAI_BASE_URL")
	if base == "" {
		base = "https://api.x.ai/v1"
	}
	model := os.Getenv("XAI_MODEL")
	if model == "" {
		model = "grok-4.5"
	}
	return &Client{
		APIKey:  key,
		BaseURL: base,
		Model:   model,
		// Reasoning models can stream slowly — generous timeout.
		HTTP: &http.Client{Timeout: 120 * time.Second},
	}, nil
}

// Message.Content is a string for plain text, or []ContentPart for
// multimodal (text + images) — use VisionMessage to build the latter.
type Message struct {
	Role       string     `json:"role"`
	Content    any        `json:"content,omitempty"`
	ToolCalls  []ToolCall `json:"tool_calls,omitempty"`
	ToolCallID string     `json:"tool_call_id,omitempty"`
}

type ContentPart struct {
	Type     string    `json:"type"` // "text" | "image_url"
	Text     string    `json:"text,omitempty"`
	ImageURL *ImageRef `json:"image_url,omitempty"`
}

type ImageRef struct {
	URL string `json:"url"` // https URL or data:image/jpeg;base64,... URI
}

// VisionMessage builds a user message carrying text plus one or more
// images (camera frames as base64 data URIs, or hosted URLs).
func VisionMessage(text string, imageURLs ...string) Message {
	parts := []ContentPart{{Type: "text", Text: text}}
	for _, u := range imageURLs {
		parts = append(parts, ContentPart{Type: "image_url", ImageURL: &ImageRef{URL: u}})
	}
	return Message{Role: "user", Content: parts}
}

type Tool struct {
	Type     string       `json:"type"`
	Function *ToolFuncDef `json:"function,omitempty"`
}

type ToolFuncDef struct {
	Name        string `json:"name"`
	Description string `json:"description"`
	Parameters  any    `json:"parameters"`
}

type ToolCall struct {
	ID       string `json:"id"`
	Type     string `json:"type"`
	Function struct {
		Name      string `json:"name"`
		Arguments string `json:"arguments"`
	} `json:"function"`
}

type chatRequest struct {
	Model    string    `json:"model"`
	Messages []Message `json:"messages"`
	Tools    []Tool    `json:"tools,omitempty"`
	Stream   bool      `json:"stream,omitempty"`
}

type ChatResponse struct {
	Choices []struct {
		Message      Message `json:"message"`
		FinishReason string  `json:"finish_reason"`
	} `json:"choices"`
}

// Chat sends a non-streaming chat completion request.
func (c *Client) Chat(messages []Message, tools []Tool) (*ChatResponse, error) {
	body, err := json.Marshal(chatRequest{Model: c.Model, Messages: messages, Tools: tools})
	if err != nil {
		return nil, err
	}
	req, err := http.NewRequest("POST", c.BaseURL+"/chat/completions", bytes.NewReader(body))
	if err != nil {
		return nil, err
	}
	req.Header.Set("Authorization", "Bearer "+c.APIKey)
	req.Header.Set("Content-Type", "application/json")

	resp, err := c.HTTP.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		var buf bytes.Buffer
		buf.ReadFrom(resp.Body)
		return nil, fmt.Errorf("grok api error %d: %s", resp.StatusCode, buf.String())
	}

	var out ChatResponse
	if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
		return nil, err
	}
	return &out, nil
}

// ChatStream sends a streaming chat completion request and calls onDelta
// for each text chunk as it arrives.
func (c *Client) ChatStream(messages []Message, onDelta func(string)) error {
	body, err := json.Marshal(chatRequest{Model: c.Model, Messages: messages, Stream: true})
	if err != nil {
		return err
	}
	req, err := http.NewRequest("POST", c.BaseURL+"/chat/completions", bytes.NewReader(body))
	if err != nil {
		return err
	}
	req.Header.Set("Authorization", "Bearer "+c.APIKey)
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", "text/event-stream")

	resp, err := c.HTTP.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		var buf bytes.Buffer
		buf.ReadFrom(resp.Body)
		return fmt.Errorf("grok api error %d: %s", resp.StatusCode, buf.String())
	}

	scanner := bufio.NewScanner(resp.Body)
	scanner.Buffer(make([]byte, 0, 64*1024), 1024*1024)
	for scanner.Scan() {
		line := scanner.Text()
		if !strings.HasPrefix(line, "data: ") {
			continue
		}
		data := strings.TrimPrefix(line, "data: ")
		if data == "[DONE]" {
			break
		}
		var chunk struct {
			Choices []struct {
				Delta struct {
					Content string `json:"content"`
				} `json:"delta"`
			} `json:"choices"`
		}
		if err := json.Unmarshal([]byte(data), &chunk); err != nil {
			continue
		}
		if len(chunk.Choices) > 0 && chunk.Choices[0].Delta.Content != "" {
			onDelta(chunk.Choices[0].Delta.Content)
		}
	}
	return scanner.Err()
}
