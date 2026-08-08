// Imagine: image and video generation, plus video extension (last-frame
// continuation) for chaining shots — the core of the world-state engine's
// location rendering.
package grok

import (
	"bytes"
	"encoding/json"
	"fmt"
	"net/http"
	"time"
)

type ImageResponse struct {
	Data []struct {
		URL string `json:"url"`
	} `json:"data"`
}

// GenerateImage creates a still image from a text prompt.
func (c *Client) GenerateImage(prompt string) (*ImageResponse, error) {
	body, _ := json.Marshal(map[string]any{
		"model":  "grok-imagine-image-quality",
		"prompt": prompt,
	})
	var out ImageResponse
	if err := c.postJSON("/images/generations", body, &out); err != nil {
		return nil, err
	}
	return &out, nil
}

type videoJobResponse struct {
	RequestID string `json:"request_id"`
}

type VideoResult struct {
	Status string `json:"status"` // "done" | "failed" | "expired"
	Video  struct {
		URL string `json:"url"`
	} `json:"video"`
}

// GenerateVideo starts a video generation job from a prompt and an optional
// seed image URL (image-to-video). Returns a request ID — poll PollVideo
// until status is "done".
func (c *Client) GenerateVideo(prompt, imageURL string, durationSec int) (string, error) {
	req := map[string]any{
		"model":    "grok-imagine-video-1.5",
		"prompt":   prompt,
		"duration": durationSec,
	}
	if imageURL != "" {
		req["image"] = map[string]string{"url": imageURL}
	}
	body, _ := json.Marshal(req)
	var out videoJobResponse
	if err := c.postJSON("/videos/generations", body, &out); err != nil {
		return "", err
	}
	return out.RequestID, nil
}

// ExtendVideo continues an existing video from its last frame — this is the
// chaining primitive that keeps locations visually continuous as the world
// grows. durationSec is the length of the NEW portion only (2-10s).
func (c *Client) ExtendVideo(prompt, sourceVideoURL string, durationSec int) (string, error) {
	body, _ := json.Marshal(map[string]any{
		"model":    "grok-imagine-video",
		"prompt":   prompt,
		"duration": durationSec,
		"video":    map[string]string{"url": sourceVideoURL},
	})
	var out videoJobResponse
	if err := c.postJSON("/videos/extensions", body, &out); err != nil {
		return "", err
	}
	return out.RequestID, nil
}

// PollVideo checks the status of a video generation/extension job.
func (c *Client) PollVideo(requestID string) (*VideoResult, error) {
	req, err := http.NewRequest("GET", c.BaseURL+"/videos/"+requestID, nil)
	if err != nil {
		return nil, err
	}
	req.Header.Set("Authorization", "Bearer "+c.APIKey)
	resp, err := c.HTTP.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	var out VideoResult
	if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
		return nil, err
	}
	return &out, nil
}

// WaitForVideo polls until the job is done/failed/expired or timeout elapses.
func (c *Client) WaitForVideo(requestID string, timeout time.Duration) (*VideoResult, error) {
	deadline := time.Now().Add(timeout)
	for time.Now().Before(deadline) {
		result, err := c.PollVideo(requestID)
		if err != nil {
			return nil, err
		}
		if result.Status == "done" || result.Status == "failed" || result.Status == "expired" {
			return result, nil
		}
		time.Sleep(2 * time.Second)
	}
	return nil, fmt.Errorf("timed out waiting for video %s", requestID)
}

func (c *Client) postJSON(path string, body []byte, out any) error {
	req, err := http.NewRequest("POST", c.BaseURL+path, bytes.NewReader(body))
	if err != nil {
		return err
	}
	req.Header.Set("Authorization", "Bearer "+c.APIKey)
	req.Header.Set("Content-Type", "application/json")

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
	return json.NewDecoder(resp.Body).Decode(out)
}
