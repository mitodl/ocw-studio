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
  let onCopied: jest.Mock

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
      />,
    )

  const typeQuery = async (text: string) => {
    const user = userEvent.setup()
    await user.type(screen.getByLabelText(/search existing instructors/i), text)
    return user
  }

  beforeEach(() => {
    onCopied = jest.fn()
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
    expect(screen.getByText(/not one of these/i)).toBeInTheDocument()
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

    await user.click(await screen.findByRole("button", { name: "Use this" }))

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

    await user.click(await screen.findByRole("button", { name: "Use this" }))

    expect(
      await screen.findByText("Could not add this instructor."),
    ).toBeInTheDocument()
    expect(onCopied).not.toHaveBeenCalled()
  })

  it("shows an error when the search fails", async () => {
    debouncedFetch.mockResolvedValue({ ok: false } as Response)
    renderSearch()
    await typeQuery("ada")
    expect(await screen.findByText("Search failed.")).toBeInTheDocument()
  })
})
