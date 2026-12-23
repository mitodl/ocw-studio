import React from "react"
import { screen, waitFor, act } from "@testing-library/react"
import { DragEndEvent } from "@dnd-kit/core"

import RepeatableContentListing from "./RepeatableContentListing"
import WebsiteContext from "../context/Website"
import {
  siteApiContentListingUrl,
  siteApiContentUrl,
  siteApiDetailUrl,
} from "../lib/urls"
import { IntegrationTestHelper } from "../testing_utils"
import {
  makeRepeatableConfigItem,
  makeWebsiteContentListItem,
  makeWebsiteDetail,
} from "../util/factories/websites"
import {
  RepeatableConfigItem,
  Website,
  WebsiteContentListItem,
} from "../types/websites"

jest.mock("./widgets/MarkdownEditor", () => ({
  __esModule: true,
  default: () => <div>mock</div>,
}))
jest.mock("@use-it/interval", () => ({
  __esModule: true,
  default: jest.fn(),
}))
jest.mock("posthog-js/react", () => ({
  useFeatureFlagEnabled: jest.fn().mockReturnValue(true),
}))

// Dragging can't be acted out in jsdom (nothing has a size), so the wrapper
// is replaced and its drop handler called directly.
let dropHandler: ((event: DragEndEvent) => void) | null = null
jest.mock("./SortWrapper", () => ({
  __esModule: true,
  default: (props: {
    children: React.ReactNode
    handleDragEnd: (event: DragEndEvent) => void
  }) => {
    dropHandler = props.handleDragEnd
    return <div data-testid="sort-wrapper">{props.children}</div>
  },
}))

const drop = (activeId: string, overId: string) =>
  act(async () => {
    await dropHandler!({
      active: { id: activeId },
      over: { id: overId },
    } as unknown as DragEndEvent)
  })

describe("RepeatableContentListing ordering", () => {
  let helper: IntegrationTestHelper,
    website: Website,
    configItem: RepeatableConfigItem,
    items: WebsiteContentListItem[],
    listingUrl: string,
    reorderUrl: string

  beforeEach(() => {
    SETTINGS.deletableContentTypes = []
    SETTINGS.gdrive_enabled = false
    dropHandler = null
    helper = new IntegrationTestHelper()
    website = makeWebsiteDetail()
    configItem = {
      ...makeRepeatableConfigItem("instructor"),
      order_field: "order",
    }
    items = [
      makeWebsiteContentListItem(),
      makeWebsiteContentListItem(),
      makeWebsiteContentListItem(),
    ]
    listingUrl = siteApiContentListingUrl
      .param({ name: website.name })
      .query({ offset: 0, limit: 100, type: configItem.name })
      .toString()
    reorderUrl = siteApiContentUrl
      .param({ name: website.name })
      .segment("reorder/")
      .toString()
    helper.mockGetRequest(
      siteApiDetailUrl
        .param({ name: website.name })
        .query({ only_status: true })
        .toString(),
      { sync_status: "Complete" },
    )
  })

  const renderListing = async (
    item: RepeatableConfigItem = configItem,
    count = items.length,
  ) => {
    helper.mockGetRequest(listingUrl, {
      results: items,
      count,
      next: null,
      previous: null,
    })
    helper.render(
      <WebsiteContext.Provider value={website}>
        <RepeatableContentListing configItem={item} />
      </WebsiteContext.Provider>,
    )
    await screen.findByRole("heading", { level: 2 })
    await screen.findByText(items[0].title as string)
  }

  const handles = () => screen.queryAllByRole("button", { name: /^Move / })

  it("loads the whole list and gives each row a handle", async () => {
    await renderListing()
    expect(helper.handleRequest).toHaveBeenCalledWith(
      listingUrl,
      "GET",
      expect.anything(),
    )
    expect(handles()).toHaveLength(items.length)
    handles().forEach((handle) => expect(handle).toBeEnabled())
    expect(screen.getByRole("status")).toHaveTextContent(/Drag a/)
  })

  it("has no handles for a collection that is not ordered", async () => {
    const plain = makeRepeatableConfigItem("instructor")
    listingUrl = siteApiContentListingUrl
      .param({ name: website.name })
      .query({ offset: 0, type: plain.name })
      .toString()
    await renderListing(plain)
    expect(handles()).toHaveLength(0)
    expect(screen.queryByTestId("sort-wrapper")).toBeNull()
  })

  it("turns the handles off when only part of the list is loaded", async () => {
    await renderListing(configItem, items.length + 5)
    handles().forEach((handle) => expect(handle).toBeDisabled())
  })

  it("saves the new order when a row is dropped", async () => {
    helper.mockPostRequest(reorderUrl, {}, 204)
    await renderListing()
    await drop(items[2].text_id, items[0].text_id)
    await waitFor(() =>
      expect(helper.handleRequest).toHaveBeenCalledWith(
        reorderUrl,
        "POST",
        expect.objectContaining({
          body: {
            type: configItem.name,
            text_ids: [items[2].text_id, items[0].text_id, items[1].text_id],
          },
        }),
      ),
    )
    expect(screen.getByRole("status")).not.toHaveTextContent(/could not/)
  })

  it("says so when the new order could not be saved", async () => {
    helper.mockPostRequest(reorderUrl, {}, 400)
    await renderListing()
    await drop(items[0].text_id, items[1].text_id)
    await waitFor(() =>
      expect(screen.getByRole("status")).toHaveTextContent(
        "The new order could not be saved.",
      ),
    )
  })

  it("does nothing when a row is dropped where it was", async () => {
    await renderListing()
    await drop(items[0].text_id, items[0].text_id)
    expect(helper.handleRequest).not.toHaveBeenCalledWith(
      reorderUrl,
      "POST",
      expect.anything(),
    )
  })
})
