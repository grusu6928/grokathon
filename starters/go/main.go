package main

import (
	"fmt"
	"os"

	"grokathon/starters/go/grok"
)

func main() {
	client, err := grok.NewClientFromEnv()
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}

	fmt.Println("--- streaming chat ---")
	err = client.ChatStream([]grok.Message{
		{Role: "user", Content: "Say hello in five words, then stop."},
	}, func(delta string) {
		fmt.Print(delta)
	})
	fmt.Println()
	if err != nil {
		fmt.Fprintln(os.Stderr, "stream error:", err)
		os.Exit(1)
	}

	fmt.Println("--- non-streaming chat + tool call example ---")
	weatherTool := grok.Tool{
		Type: "function",
		Function: &grok.ToolFuncDef{
			Name:        "get_weather",
			Description: "Get current weather for a city",
			Parameters: map[string]any{
				"type": "object",
				"properties": map[string]any{
					"city": map[string]any{"type": "string"},
				},
				"required": []string{"city"},
			},
		},
	}
	resp, err := client.Chat([]grok.Message{
		{Role: "user", Content: "What's the weather in San Francisco?"},
	}, []grok.Tool{weatherTool})
	if err != nil {
		fmt.Fprintln(os.Stderr, "chat error:", err)
		os.Exit(1)
	}
	msg := resp.Choices[0].Message
	if len(msg.ToolCalls) > 0 {
		tc := msg.ToolCalls[0]
		fmt.Printf("model wants to call %s(%s)\n", tc.Function.Name, tc.Function.Arguments)
	} else {
		fmt.Println(msg.Content)
	}
}
