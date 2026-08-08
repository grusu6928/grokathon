// Voice: realtime speech-to-speech over WebSocket. This is protocol-level —
// it wires session config, event send/receive, and tool-call handling
// correctly per the Grok Voice Agent spec. Mic capture / speaker playback
// are left to the caller (platform-specific), so this is testable with
// text input before any audio hardware is wired up.
package grok

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/url"

	"github.com/gorilla/websocket"
)

type VoiceSession struct {
	conn *websocket.Conn
}

// ConnectVoice opens a realtime voice session. voiceName e.g. "eve".
func (c *Client) ConnectVoice(instructions, voiceName string, tools []Tool) (*VoiceSession, error) {
	u, err := url.Parse(c.BaseURL)
	if err != nil {
		return nil, err
	}
	wsURL := fmt.Sprintf("wss://%s/v1/realtime?model=grok-voice-latest", u.Host)

	header := http.Header{}
	header.Set("Authorization", "Bearer "+c.APIKey)

	conn, _, err := websocket.DefaultDialer.Dial(wsURL, header)
	if err != nil {
		return nil, fmt.Errorf("voice connect: %w", err)
	}
	sess := &VoiceSession{conn: conn}

	toolDefs := make([]map[string]any, 0, len(tools))
	for _, t := range tools {
		toolDefs = append(toolDefs, map[string]any{
			"type":        "function",
			"name":        t.Function.Name,
			"description": t.Function.Description,
			"parameters":  t.Function.Parameters,
		})
	}

	err = sess.send(map[string]any{
		"type": "session.update",
		"session": map[string]any{
			"voice":         voiceName,
			"instructions":  instructions,
			"turn_detection": map[string]any{"type": "server_vad"},
			"audio": map[string]any{
				"input":  map[string]any{"format": map[string]any{"type": "audio/pcm", "rate": 24000}},
				"output": map[string]any{"format": map[string]any{"type": "audio/pcm", "rate": 24000}},
			},
			"tools": toolDefs,
		},
	})
	if err != nil {
		conn.Close()
		return nil, err
	}
	return sess, nil
}

func (s *VoiceSession) send(event map[string]any) error {
	return s.conn.WriteJSON(event)
}

// SendText sends a text turn (useful for testing without a mic).
func (s *VoiceSession) SendText(text string) error {
	if err := s.send(map[string]any{
		"type": "conversation.item.create",
		"item": map[string]any{
			"type": "message",
			"role": "user",
			"content": []map[string]any{
				{"type": "input_text", "text": text},
			},
		},
	}); err != nil {
		return err
	}
	return s.send(map[string]any{"type": "response.create"})
}

// SubmitToolResult answers a function_call_arguments.done event and
// resumes the response.
func (s *VoiceSession) SubmitToolResult(callID, result string) error {
	if err := s.send(map[string]any{
		"type": "conversation.item.create",
		"item": map[string]any{
			"type":    "function_call_output",
			"call_id": callID,
			"output":  result,
		},
	}); err != nil {
		return err
	}
	return s.send(map[string]any{"type": "response.create"})
}

type VoiceEvent struct {
	Type string `json:"type"`
	// present on response.function_call_arguments.done
	CallID    string `json:"call_id,omitempty"`
	Name      string `json:"name,omitempty"`
	Arguments string `json:"arguments,omitempty"`
	// present on response.output_audio.delta
	Delta string `json:"delta,omitempty"`
	// present on conversation.item.input_audio_transcription.updated
	Transcript string `json:"transcript,omitempty"`
}

// Listen blocks, calling onEvent for every server event, until the
// connection closes or onEvent returns false.
func (s *VoiceSession) Listen(onEvent func(VoiceEvent) bool) error {
	for {
		_, raw, err := s.conn.ReadMessage()
		if err != nil {
			return err
		}
		var ev VoiceEvent
		if err := json.Unmarshal(raw, &ev); err != nil {
			continue
		}
		if !onEvent(ev) {
			return nil
		}
	}
}

func (s *VoiceSession) Close() error {
	return s.conn.Close()
}
