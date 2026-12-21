import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Chat } from "./components/Chat";
import { fitted, imageUrl, isImage, MAX_EDGE, shrink } from "./images";

const listed = (images: boolean) => ({
  models: [{ id: "m", name: "M", description: null, efforts: [], default_effort: null, is_default: true, images }],
  error: null,
});

const show = (over: Partial<Parameters<typeof Chat>[0]> = {}) => {
  const props = {
    project: "0123456789ab",
    chat: [],
    streaming: "",
    busy: false,
    connected: true,
    error: null,
    agent: "claude" as const,
    agents: [{ name: "claude" as const, available: true, reason: null }],
    onSend: vi.fn(),
    onStop: vi.fn(),
    onUpload: vi.fn(async (file: File) => file.name),
    onSelectAgent: vi.fn(),
    webSearch: false,
    onSetWebSearch: vi.fn(),
    model: null,
    effort: null,
    onSelectModel: vi.fn(),
    ...over,
  };
  return { props, ...render(<Chat {...props} />) };
};
const serve = (images: boolean) =>
  vi.stubGlobal("fetch", vi.fn(async () => ({ ok: true, json: async () => listed(images) })));
const png = new File(["x"], "image.png", { type: "image/png" });
const send = () => screen.getByRole("button", { name: "Send" }) as HTMLButtonElement;

beforeEach(() => {
  Element.prototype.scrollIntoView = vi.fn();
  serve(true);
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("attaching images", () => {
  it("sends a pasted image with the message, by name", async () => {
    const { props } = show();
    const box = screen.getByRole("textbox");
    fireEvent.paste(box, { clipboardData: { files: [png], getData: () => "" } });
    expect((await screen.findByAltText("image.png")).getAttribute("src")).toBe(
      "/api/projects/0123456789ab/uploads/image.png",
    );
    fireEvent.change(box, { target: { value: "plan this" } });
    await waitFor(() => expect(send().disabled).toBe(false));
    fireEvent.click(send());
    expect(props.onSend).toHaveBeenCalledWith("Attached: image.png\n\nplan this", ["image.png"]);
    expect(screen.queryByAltText("image.png")).toBeNull();
  });

  it("leaves text copied from a spreadsheet, which carries a picture too, as text", () => {
    const { props } = show();
    fireEvent.paste(screen.getByRole("textbox"), { clipboardData: { files: [png], getData: () => "a\tb" } });
    expect(props.onUpload).not.toHaveBeenCalled();
  });

  it("takes dropped files, tables among them, and names only the images as images", async () => {
    const { props, container } = show();
    const files = [png, new File(["a"], "a.csv")];
    fireEvent.drop(container.querySelector(".chat")!, { dataTransfer: { files, types: ["Files"] } });
    await screen.findByText("a.csv");
    await waitFor(() => expect(send().disabled).toBe(false));
    fireEvent.click(send());
    expect(props.onSend).toHaveBeenCalledWith("Attached: image.png, a.csv", ["image.png"]);
  });

  it("does not send an image to a model that reads none", async () => {
    serve(false);
    show();
    fireEvent.paste(screen.getByRole("textbox"), { clipboardData: { files: [png], getData: () => "" } });
    await screen.findByText(/does not read images/);
    expect(send().disabled).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "remove image.png" }));
    expect(screen.queryByText(/does not read images/)).toBeNull();
  });

  it("shows the images of an earlier message", () => {
    show({ chat: [{ role: "user", text: "Attached: a b.png", images: ["a b.png"] }] });
    expect(screen.getByAltText("a b.png").closest("a")?.getAttribute("href")).toBe(
      "/api/projects/0123456789ab/uploads/a%20b.png",
    );
  });

  it("forgets what was attached when another project is opened", async () => {
    const { props, rerender } = show();
    fireEvent.paste(screen.getByRole("textbox"), { clipboardData: { files: [png], getData: () => "" } });
    await screen.findByAltText("image.png");
    rerender(<Chat {...props} project="ba9876543210" />);
    expect(screen.queryByAltText("image.png")).toBeNull();
  });
});

describe("fitting an image", () => {
  it("knows images by their suffix, and where one is served", () => {
    expect(["a.PNG", "b.jpeg", "c.webp"].every(isImage)).toBe(true);
    expect(["a.csv", "b.svg", "png"].some(isImage)).toBe(false);
    expect(imageUrl("p", "図 1.png")).toBe("/api/projects/p/uploads/%E5%9B%B3%201.png");
  });

  it("scales the longest edge down to the limit, and never up", () => {
    expect(fitted(800, 600)).toEqual({ width: 800, height: 600 });
    expect(fitted(MAX_EDGE * 2, 1000)).toEqual({ width: MAX_EDGE, height: 500 });
    expect(fitted(10, MAX_EDGE * 100)).toEqual({ width: 1, height: MAX_EDGE });
  });

  it("uploads a file that fits, or that the browser cannot read, as it is", async () => {
    vi.stubGlobal("createImageBitmap", async () => ({ width: 10, height: 10, close: () => {} }));
    expect(await shrink(png)).toBe(png);
    vi.stubGlobal("createImageBitmap", async () => Promise.reject(new Error("no image")));
    expect(await shrink(png)).toBe(png);
  });
});
