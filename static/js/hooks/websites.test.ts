import { act, renderHook, waitFor } from "@testing-library/react"

import { Website } from "../types/websites"
import { makeWebsites } from "../util/factories/websites"
import {
  fetchWebsiteOptionsByUrlPath,
  formatWebsiteOptions,
  useWebsiteSelectOptions,
} from "./websites"
import * as apiUtils from "../lib/api/util"
import { siteApiListingUrl } from "../lib/urls"

jest.mock("../lib/api/util", () => ({
  ...jest.requireActual("../lib/api/util"),
  debouncedFetch: jest.fn(),
}))
const debouncedFetch = jest.mocked(apiUtils.debouncedFetch)

describe("website hooks", () => {
  describe("useWebsiteSelectOptions", () => {
    let websites: Website[]

    beforeEach(() => {
      websites = makeWebsites()

      // @ts-expect-error Not mocking all the properties on Response
      debouncedFetch.mockResolvedValue({
        json: async () => ({ results: websites }),
      })
      global.mockFetch.mockReturnValue({
        json: () => ({ results: websites }),
      })
    })

    afterEach(() => {
      debouncedFetch.mockReset()
    })

    it("should fetch options on startup by default", async () => {
      const { result } = renderHook(() => useWebsiteSelectOptions())
      await waitFor(() => {
        expect(result.current.options.length).toBeGreaterThan(0)
      })
      expect(global.fetch).toHaveBeenCalledWith(
        siteApiListingUrl.query({ offset: 0 }).param({ search: "" }).toString(),
        { credentials: "include" },
      )
      expect(result.current.options).toEqual(
        formatWebsiteOptions(websites, "uuid"),
      )
    })

    //
    ;[true, false].forEach((published) => {
      it(`should set published=${String(
        published,
      )} if you pass the option`, async () => {
        renderHook(() => useWebsiteSelectOptions("uuid", published))
        await waitFor(() => {
          expect(global.fetch).toHaveBeenCalledWith(
            siteApiListingUrl
              .query({ offset: 0 })
              .param({ search: "" })
              .param({ published })
              .toString(),
            { credentials: "include" },
          )
        })
      })
    })

    it("should let you issue a debounced request with a search param if you pass a callback", async () => {
      const { result } = renderHook(() => useWebsiteSelectOptions())
      const cb = jest.fn()
      await waitFor(() => {
        expect(result.current.options.length).toBeGreaterThan(0)
      })
      await act(async () => {
        await result.current.loadOptions("search string", [], { callback: cb })
      })
      expect(debouncedFetch).toHaveBeenCalledWith(
        "website-collection",
        300,
        siteApiListingUrl
          .query({ offset: 0 })
          .param({ search: "search string" })
          .toString(),
        { credentials: "include" },
      )
      expect(cb).toHaveBeenCalledWith(formatWebsiteOptions(websites, "uuid"))
    })
  })

  describe("formatWebsiteOptions", () => {
    it("carries short_id, course number, term and year onto each option", () => {
      const [website] = makeWebsites(1)
      website.short_id = "21a.00-fall-2005"
      website.course_number = "21A.00"
      website.term = "Fall"
      website.year = "2005"
      const [option] = formatWebsiteOptions([website], "uuid")
      expect(option).toEqual({
        label: website.title,
        shortId: "21a.00-fall-2005",
        courseNumber: "21A.00",
        term: "Fall",
        year: "2005",
        value: website.uuid,
      })
    })
  })

  describe("fetchWebsiteOptionsByUrlPath", () => {
    const requestedUrlPaths = () =>
      global.mockFetch.mock.calls.map(([url]) =>
        new URL(url as string, "http://studio.test").searchParams.getAll(
          "url_path",
        ),
      )

    it("looks the url_paths up exactly and returns them as options keyed by url_path", async () => {
      const websites = makeWebsites(2)
      global.mockFetch.mockResolvedValue({
        ok: true,
        json: async () => ({ results: websites }),
      })

      const options = await fetchWebsiteOptionsByUrlPath([
        "courses/a",
        "courses/b",
      ])

      expect(global.fetch).toHaveBeenCalledWith(
        "/api/websites/?limit=2&url_path=courses%2Fa&url_path=courses%2Fb",
        { credentials: "include" },
      )
      expect(options).toEqual(formatWebsiteOptions(websites, "url_path"))
    })

    it("splits a long list into batches of 50", async () => {
      global.mockFetch.mockResolvedValue({
        ok: true,
        json: async () => ({ results: [] }),
      })
      const urlPaths = Array.from({ length: 120 }, (_, i) => `courses/${i}`)

      await fetchWebsiteOptionsByUrlPath(urlPaths)

      const batches = requestedUrlPaths()
      expect(batches.map((batch) => batch.length)).toEqual([50, 50, 20])
      expect(batches.flat()).toEqual(urlPaths)
    })

    it("makes no request for an empty list", async () => {
      expect(await fetchWebsiteOptionsByUrlPath([])).toEqual([])
      expect(global.fetch).not.toHaveBeenCalled()
    })

    it("rejects when a lookup request fails", async () => {
      global.mockFetch.mockResolvedValue({ ok: false, status: 500 })
      await expect(
        fetchWebsiteOptionsByUrlPath(["courses/a"]),
      ).rejects.toThrow()
    })
  })
})
