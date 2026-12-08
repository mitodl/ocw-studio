import { act, renderHook, waitFor } from "@testing-library/react"

import { Website } from "../types/websites"
import { makeWebsites } from "../util/factories/websites"
import { formatWebsiteOptions, useWebsiteSelectOptions } from "./websites"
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
})
