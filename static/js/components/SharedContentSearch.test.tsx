import React from "react"
import { render, screen, waitFor } from "@testing-library/react"
import userEvent from "@testing-library/user-event"

import * as apiUtil from "../lib/api/util"
import { siteApiContentUrl } from "../lib/urls"
import { SharedContentResult } from "../types/websites"
import SharedContentSearch from "./SharedContentSearch"

jest.mock("../lib/api/util", () => ({
  ...jest.requireActual("../lib/api/util"),
  debouncedFetch: jest.fn(),
}))
const debouncedFetch = jest.mocked(apiUtil.debouncedFetch)

const makeResult = (
  overrides: Partial<SharedContentResult> = {},
): SharedContentResult => ({
  text_id: "aaaa-1111",
  title: "Prof. Ada Lovelace",
  metadata: { first_name: "Ada", last_name: "Lovelace" },
  site_count: 1,
  sites: [{ name: "course-one", title: "Course One", short_id: "1.01" }],
  ...overrides,
})

describe("SharedContentSearch", () => {
  const baseUrl = siteApiContentUrl.param({ name: "my-site" }).toString()
  let onCopied: jest.Mock, onSelectionChange: jest.Mock

  const mockResults = (results: SharedContentResult[]) =>
    debouncedFetch.mockResolvedValue({
      ok: true,
      json: async () => ({ results }),
    } as Response)

  const renderSearch = () =>
    render(
      <SharedContentSearch
        websiteName="my-site"
        contentType="instructor"
        labelSingular="Instructor"
        onCopied={onCopied}
        onSelectionChange={onSelectionChange}
      />,
    )

  const typeQuery = async (text: string) => {
    const user = userEvent.setup()
    await user.type(screen.getByLabelText(/search existing instructors/i), text)
    return user
  }

  beforeEach(() => {
    onCopied = jest.fn()
    onSelectionChange = jest.fn()
    debouncedFetch.mockReset()
    global.mockFetch.mockReset()
  })

  it("does not search until two characters are typed", async () => {
    renderSearch()
    await typeQuery("a")
    expect(debouncedFetch).not.toHaveBeenCalled()
  })

  it("searches the shared endpoint with the type and the typed text", async () => {
    mockResults([])
    renderSearch()
    await typeQuery("Dr. Ada")
    await waitFor(() =>
      expect(debouncedFetch).toHaveBeenLastCalledWith(
        "shared-content",
        300,
        `${baseUrl}shared/?type=instructor&q=Dr.%20Ada`,
        { credentials: "include" },
      ),
    )
    expect(
      await screen.findByText(/no match on other sites/i),
    ).toBeInTheDocument()
  })

  it("lists matches with the sites that hold them", async () => {
    mockResults([
      makeResult(),
      makeResult({
        text_id: "bbbb-2222",
        title: "Ada Lovelace-King",
        site_count: 7,
        sites: [
          { name: "course-two", title: "Course Two", short_id: "2.02" },
          { name: "course-three", title: "Course Three", short_id: "3.03" },
        ],
      }),
    ])
    renderSearch()
    await typeQuery("ada")

    expect(await screen.findByText("Prof. Ada Lovelace")).toBeInTheDocument()
    expect(screen.getByText(/on 1 site: 1\.01$/)).toBeInTheDocument()
    expect(screen.getByText("Ada Lovelace-King")).toBeInTheDocument()
    expect(
      screen.getByText(/on 7 sites: 2\.02, 3\.03, \.\.\./),
    ).toBeInTheDocument()
    expect(screen.getByLabelText(/none of these/i)).toBeChecked()
    expect(onSelectionChange).toHaveBeenLastCalledWith(false)
  })

  it("copies the chosen match into the site and reports it", async () => {
    const copied = { text_id: "aaaa-1111", title: "Prof. Ada Lovelace" }
    mockResults([makeResult()])
    global.mockFetch.mockResolvedValue({
      ok: true,
      json: async () => copied,
    })
    renderSearch()
    const user = await typeQuery("ada")

    await user.click(await screen.findByLabelText(/Prof\. Ada Lovelace/))
    expect(onSelectionChange).toHaveBeenLastCalledWith(true)
    await user.click(
      screen.getByRole("button", { name: "Add Prof. Ada Lovelace" }),
    )

    await waitFor(() => expect(onCopied).toHaveBeenCalledWith(copied))
    expect(global.mockFetch).toHaveBeenCalledWith(
      `${baseUrl}copy_shared/`,
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify({ type: "instructor", text_id: "aaaa-1111" }),
      }),
    )
  })

  it("shows an error and does not report a copy that failed", async () => {
    mockResults([makeResult()])
    global.mockFetch.mockResolvedValue({ ok: false, json: async () => ({}) })
    renderSearch()
    const user = await typeQuery("ada")

    await user.click(await screen.findByLabelText(/Prof\. Ada Lovelace/))
    expect(onSelectionChange).toHaveBeenLastCalledWith(true)
    await user.click(
      screen.getByRole("button", { name: "Add Prof. Ada Lovelace" }),
    )

    expect(
      await screen.findByText("Could not add this instructor."),
    ).toBeInTheDocument()
    expect(onCopied).not.toHaveBeenCalled()
  })

  it("lets the buttons be used again after a network error", async () => {
    mockResults([makeResult()])
    global.mockFetch.mockRejectedValue(new TypeError("Failed to fetch"))
    renderSearch()
    const user = await typeQuery("ada")

    await user.click(await screen.findByLabelText(/Prof\. Ada Lovelace/))
    const button = screen.getByRole("button", {
      name: "Add Prof. Ada Lovelace",
    })
    await user.click(button)

    expect(
      await screen.findByText("Could not add this instructor."),
    ).toBeInTheDocument()
    expect(button).toBeEnabled()
  })

  it.each(["Clear selection", "none of these", "typing"])(
    "clears the selection with: %s",
    async (how) => {
      mockResults([makeResult()])
      renderSearch()
      const user = await typeQuery("ada")
      await user.click(await screen.findByLabelText(/Prof\. Ada Lovelace/))
      expect(onSelectionChange).toHaveBeenLastCalledWith(true)

      if (how === "Clear selection") {
        await user.click(screen.getByRole("button", { name: how }))
      } else if (how === "none of these") {
        await user.click(screen.getByLabelText(/none of these/i))
      } else {
        await user.type(
          screen.getByLabelText(/search existing instructors/i),
          "x",
        )
      }

      await waitFor(() =>
        expect(onSelectionChange).toHaveBeenLastCalledWith(false),
      )
      expect(screen.queryByRole("button", { name: /^Add / })).toBeNull()
    },
  )

  it("ignores results that arrive for text no longer typed", async () => {
    let resolveFirst: (value: Response) => void = () => undefined
    debouncedFetch.mockReturnValueOnce(
      new Promise<Response>((resolve) => (resolveFirst = resolve)),
    )
    renderSearch()
    const user = await typeQuery("ad")
    await user.clear(screen.getByLabelText(/search existing instructors/i))
    resolveFirst({
      ok: true,
      json: async () => ({ results: [makeResult()] }),
    } as Response)
    await waitFor(() => expect(debouncedFetch).toHaveBeenCalled())
    expect(screen.queryByText("Prof. Ada Lovelace")).toBeNull()
  })

  it("shows an error when the search fails", async () => {
    debouncedFetch.mockResolvedValue({ ok: false } as Response)
    renderSearch()
    await typeQuery("ada")
    expect(await screen.findByText("Search failed.")).toBeInTheDocument()
  })
})
