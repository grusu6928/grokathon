// Grok is OpenAI-API-compatible, so the official `openai` SDK works as-is —
// just point base_url at api.x.ai. No xAI-specific package needed.
import OpenAI from "openai";

const apiKey = process.env.XAI_API_KEY;
if (!apiKey) {
  console.error("XAI_API_KEY is not set — copy ../../.env.example to ../../.env and fill it in, then `source ../../scripts/env.sh`.");
  process.exit(1);
}

const client = new OpenAI({
  apiKey,
  baseURL: process.env.XAI_BASE_URL || "https://api.x.ai/v1",
});
const model = process.env.XAI_MODEL || "grok-4.5";

async function streamingChat() {
  console.log("--- streaming chat ---");
  const stream = await client.chat.completions.create({
    model,
    messages: [{ role: "user", content: "Say hello in five words, then stop." }],
    stream: true,
  });
  for await (const chunk of stream) {
    const delta = chunk.choices[0]?.delta?.content || "";
    process.stdout.write(delta);
  }
  console.log();
}

async function toolCallChat() {
  console.log("--- non-streaming chat + tool call example ---");
  const tools = [
    {
      type: "function",
      function: {
        name: "get_weather",
        description: "Get current weather for a city",
        parameters: {
          type: "object",
          properties: { city: { type: "string" } },
          required: ["city"],
        },
      },
    },
  ];
  const resp = await client.chat.completions.create({
    model,
    messages: [{ role: "user", content: "What's the weather in San Francisco?" }],
    tools,
  });
  const msg = resp.choices[0].message;
  if (msg.tool_calls?.length) {
    const tc = msg.tool_calls[0];
    console.log(`model wants to call ${tc.function.name}(${tc.function.arguments})`);
  } else {
    console.log(msg.content);
  }
}

await streamingChat();
await toolCallChat();
