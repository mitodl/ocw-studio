import { useRequest } from "redux-query-react"
import { splitEvery, uniqBy } from "ramda"

import { Additional, Option } from "../components/widgets/SelectField"
import { useWebsite } from "../context/Website"
import {
  websiteContentDetailRequest,
  WebsiteListingResponse,
} from "../query-configs/websites"
import { useSelector } from "react-redux"
import { getWebsiteContentDetailCursor } from "../selectors/websites"
import { Website, WebsiteContent } from "../types/websites"
import { useCallback, useEffect, useState } from "react"
import { siteApi, siteApiListingUrl } from "../lib/urls"
import { debouncedFetch } from "../lib/api/util"
import { QueryState } from "redux-query"
import { LoadOptions } from "react-select-async-paginate"

/**
 * A SelectField Option that is specific to websites.
 */
export interface WebsiteOption extends Option {
  shortId: string
  // course number / term / year, used to disambiguate same-titled courses in
  // pickers
  courseNumber?: string | null
  term?: string | null
  year?: string | null
}

/**
 * Hook for fetching and accessing a WebsiteContent object
 * given a uuid. As easy as:
 *
 * ```ts
 * const content = useWebsiteContent(uuid)
 * ```
 *
 * Note that this hook depends on `useWebsite`, so it must be
 * called inside of `WebsiteContext.Provider`.
 */
export function useWebsiteContent(
  uuid: string,
  requestContentContext = false,
): [WebsiteContent | null, QueryState] {
  const website = useWebsite()

  const contentParams = {
    name: website.name,
    textId: uuid,
  }

  const [request] = useRequest(
    websiteContentDetailRequest(contentParams, requestContentContext),
  )

  const websiteContentDetailSelector = useSelector(
    getWebsiteContentDetailCursor,
  )

  const resource = websiteContentDetailSelector(contentParams)

  return [resource, request]
}

/**
 * Format an array of Website objects into an array of Option
 * objects, which can be passed to a Select field.
 *
 * The `valueField` argument indicates what field on the Website
 * you'd like to use for a user-readable label.
 */
export const formatWebsiteOptions = (
  websites: Website[],
  valueField: string,
): WebsiteOption[] =>
  websites.map((website) => ({
    label: website.title,
    shortId: website.short_id,
    courseNumber: website.course_number,
    term: website.term,
    year: website.year,
    value: website[valueField],
  }))

// How many url_paths to look up per request: the listing returns at most 100
// sites a page, and fewer paths keep the request URL comfortably short.
const URL_PATH_LOOKUP_BATCH_SIZE = 50

/**
 * Fetch the websites whose url_path is exactly one of `urlPaths`, as select
 * options keyed by url_path.
 *
 * Unlike the typeahead search, this finds known sites wherever they would fall
 * in the search results, e.g. the courses a course list already holds.
 */
export async function fetchWebsiteOptionsByUrlPath(
  urlPaths: string[],
): Promise<WebsiteOption[]> {
  const batches = await Promise.all(
    splitEvery(URL_PATH_LOOKUP_BATCH_SIZE, urlPaths).map(async (batch) => {
      // repeated url_path params, which the url-assembler can't produce
      // without changing how every URL renders its arrays
      const params = new URLSearchParams({ limit: String(batch.length) })
      batch.forEach((urlPath) => params.append("url_path", urlPath))
      const response = await fetch(`${siteApi.toString()}?${params}`, {
        credentials: "include",
      })
      if (!response.ok) {
        throw new Error(`Website lookup failed with status ${response.status}`)
      }
      const json: WebsiteListingResponse = await response.json()
      return formatWebsiteOptions(json.results, "url_path")
    }),
  )
  return batches.flat()
}

interface ReturnProps {
  options: WebsiteOption[]
  loadOptions: LoadOptions<
    WebsiteOption,
    WebsiteOption[],
    Additional | undefined
  >
}

/**
 * Hook for fetching websites for use in a select component
 *
 * The hook returns two things, an array of `Option` objects which
 * can be directly used in a `Select` field and a `loadOptions` function
 * which can be used to fetch new options.
 */
export function useWebsiteSelectOptions(
  valueField = "uuid",
  published: boolean | undefined = undefined,
): ReturnProps {
  const [options, setOptions] = useState<WebsiteOption[]>([])

  const loadOptions = useCallback(
    async (
      inputValue: string,
      loadedOptions: WebsiteOption[],
      additional?: Additional,
    ) => {
      const url = siteApiListingUrl
        .query({ offset: loadedOptions.length })
        .param({ search: inputValue })
        .param(published !== undefined ? { published } : {})
        .toString()

      // using plain fetch rather than redux-query here because this
      // use-case doesn't exactly jibe with redux-query: we need to issue
      // a request programmatically on user input.
      //
      // if we're not operating in callback-mode then we can use a plain fetch
      // instead (which lets us sidestep an issue with debouncedFetch calls
      // running on component mount)
      const response = additional?.callback
        ? await debouncedFetch("website-collection", 300, url, {
            credentials: "include",
          })
        : await fetch(url, { credentials: "include" })

      if (!response) {
        // this happens if this fetch was ignored in favor of a later fetch
        return {
          hasMore: true, // so one can try again
          options: [], // nothing new
        }
      }
      const json: WebsiteListingResponse = await response.json()
      const { results } = json
      const paginationValues = {
        hasMore: Boolean(json.next),
      }

      const options = formatWebsiteOptions(results, valueField)
      setOptions((current) =>
        uniqBy((option) => option.value, [...current, ...options]),
      )
      if (additional?.callback) {
        additional.callback(options)
      }
      return {
        options,
        ...paginationValues,
      }
    },
    [setOptions, valueField, published],
  )

  // on startup we want to fetch options initially so defaultOptions can
  // be set on SelectField components which consume the output from this hook
  useEffect(() => {
    let mounted = true
    if (mounted) {
      loadOptions("", [], {})
    }
    return () => {
      mounted = false
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  return { options, loadOptions }
}
