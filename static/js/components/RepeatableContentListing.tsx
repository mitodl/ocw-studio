import React, {
  MouseEvent as ReactMouseEvent,
  useCallback,
  useState,
} from "react"
import { Link, Route, useLocation } from "react-router-dom"
import { useMutation, useRequest } from "redux-query-react"
import { useSelector, useStore } from "react-redux"
import { QueryConfig, requestAsync } from "redux-query"
import useInterval from "@use-it/interval"
import { isNil } from "ramda"
import { DragEndEvent } from "@dnd-kit/core"
import { arrayMove, useSortable } from "@dnd-kit/sortable"
import { CSS } from "@dnd-kit/utilities"

import DriveSyncStatusIndicator from "./DriveSyncStatusIndicator"
import PaginationControls from "./PaginationControls"

import { GOOGLE_DRIVE_SYNC_PROCESSING_STATES } from "../constants"
import { siteContentDetailUrl, siteContentNewUrl } from "../lib/urls"
import { addDefaultFields } from "../lib/site_content"
import {
  syncWebsiteContentMutation,
  websiteContentListingRequest,
  WebsiteContentListingResponse,
  websiteStatusRequest,
  deleteWebsiteContentMutation,
  reorderWebsiteContentMutation,
} from "../query-configs/websites"
import { getWebsiteContentListingCursor } from "../selectors/websites"

import {
  ContentListingParams,
  RepeatableConfigItem,
  WebsiteContentListItem,
} from "../types/websites"
import { ListItemProps, StudioList, StudioListItem } from "./StudioList"
import SortWrapper from "./SortWrapper"
import { useURLParamFilter, usePagination } from "../hooks/search"
import { singular } from "pluralize"
import SiteContentEditorDrawer from "./SiteContentEditorDrawer"
import { useWebsite } from "../context/Website"
import { formatUpdatedOn } from "../util/websites"
import Dialog from "./Dialog"
import { useFeatureFlag } from "../lib/util"
import {
  FEATURE_FLAG_CONTENT_DELETABLE,
  FEATURE_FLAG_ADD_VIDEO_RESOURCE,
} from "../common/feature_flags"

const REFERENCED_CONTENT_ERROR =
  "This is currently being used elsewhere and cannot be deleted."

// The most the listing API returns at once. A list that authors order is
// loaded whole, so that all of it can be rearranged.
const ORDERED_LISTING_LIMIT = 100

/**
 * A row of a list that authors put in order: a list item with a handle to
 * drag it by (or to move it with the keyboard).
 */
function SortableListItem(
  props: ListItemProps & { id: string; disabled: boolean },
): JSX.Element {
  const { id, disabled, ...itemProps } = props
  const { attributes, listeners, setNodeRef, transform, transition } =
    useSortable({ id, disabled })
  return (
    <StudioListItem
      {...itemProps}
      itemRef={setNodeRef}
      style={{
        transform: CSS.Transform.toString(transform),
        transition: transition ?? undefined,
      }}
      leading={
        <button
          type="button"
          className="transparent-button drag-handle mr-2"
          aria-label={`Move ${itemProps.title}`}
          disabled={disabled}
          {...attributes}
          {...listeners}
        >
          <i className="material-icons">drag_indicator</i>
        </button>
      }
    />
  )
}

export default function RepeatableContentListing(props: {
  configItem: RepeatableConfigItem
}): JSX.Element | null {
  const store = useStore()
  const { configItem } = props
  const isResource = configItem.name === "resource"

  const website = useWebsite()

  const isContentDeletable = useFeatureFlag(FEATURE_FLAG_CONTENT_DELETABLE)
  const isAddVideoEnabled = useFeatureFlag(FEATURE_FLAG_ADD_VIDEO_RESOURCE)

  const isDeletable =
    isContentDeletable &&
    SETTINGS.deletableContentTypes.includes(configItem.name)

  const getListingParams = useCallback(
    (search: string): ContentListingParams => {
      const qsParams = new URLSearchParams(search)
      const offset = Number(qsParams.get("offset") ?? 0)
      const searchString = qsParams.get("q")

      const params: ContentListingParams = {
        name: website.name,
        type: configItem.name,
        offset,
      }
      if (configItem.order_field) {
        params.limit = ORDERED_LISTING_LIMIT
      }
      if (searchString) {
        params.search = searchString
      }
      return params
    },
    [website, configItem],
  )

  const { listingParams, searchInput, setSearchInput } =
    useURLParamFilter(getListingParams)

  const [, fetchWebsiteContentListing] = useRequest(
    websiteContentListingRequest(listingParams, false, false),
  )

  const listing: WebsiteContentListingResponse = useSelector(
    getWebsiteContentListingCursor,
  )(listingParams)

  const [{ isPending: syncIsPending }, syncWebsiteContent] = useMutation(() =>
    syncWebsiteContentMutation(website.name),
  )

  useInterval(
    async () => {
      if (
        SETTINGS.gdrive_enabled &&
        isResource &&
        website &&
        (isNil(website.gdrive_url) ||
          (website.sync_status &&
            GOOGLE_DRIVE_SYNC_PROCESSING_STATES.includes(website.sync_status)))
      ) {
        const response = await store.dispatch(
          // This will update the DriveSyncStatusIndicator
          requestAsync(websiteStatusRequest(website.name)),
        )
        if (
          response.body.sync_status &&
          !GOOGLE_DRIVE_SYNC_PROCESSING_STATES.includes(
            response.body.sync_status,
          )
        ) {
          // This will update the content listing
          await store.dispatch(
            requestAsync(
              websiteContentListingRequest(listingParams, false, false),
            ),
          )
        }
      }
    },
    website ? 5000 : null,
  )

  const labelSingular = configItem.label_singular ?? singular(configItem.label)

  // The order shown while a new one is being saved, as text_ids.
  const [pendingOrder, setPendingOrder] = useState<string[] | null>(null)
  const [orderError, setOrderError] = useState<string | null>(null)
  const [, reorderContent] = useMutation((textIds: string[]): QueryConfig =>
    reorderWebsiteContentMutation(website.name, configItem.name, textIds),
  )

  const results: WebsiteContentListItem[] = listing.results
  const items = pendingOrder
    ? pendingOrder.flatMap((textId) =>
        results.filter((item) => item.text_id === textId),
      )
    : results
  // Only a whole, unfiltered list can be put in order.
  const canReorder =
    Boolean(configItem.order_field) &&
    !listingParams.search &&
    results.length > 1 &&
    (listing.count ?? 0) <= results.length

  const onDragEnd = async (event: DragEndEvent) => {
    const { active, over } = event
    if (!over || active.id === over.id || pendingOrder) {
      return
    }
    const textIds = results.map((item) => item.text_id)
    const newOrder = arrayMove(
      textIds,
      textIds.indexOf(active.id),
      textIds.indexOf(over.id),
    )
    setPendingOrder(newOrder)
    setOrderError(null)
    const response = await reorderContent(newOrder)
    if (!response || response.status >= 400) {
      setOrderError("The new order could not be saved.")
    }
    fetchWebsiteContentListing && (await fetchWebsiteContentListing())
    setPendingOrder(null)
    await store.dispatch(requestAsync(websiteStatusRequest(website.name)))
  }

  const onSubmitContentSync = async (
    event: ReactMouseEvent<HTMLLIElement | HTMLButtonElement, MouseEvent>,
  ) => {
    event.preventDefault()
    if (syncIsPending) {
      return
    }
    await syncWebsiteContent()
    await store.dispatch(requestAsync(websiteStatusRequest(website.name)))
  }

  const { search } = useLocation()
  const searchParams = new URLSearchParams(search)

  const pages = usePagination(listing.count ?? 0)

  const [deleteModal, setDeleteModal] = useState(false)
  const [selectedContent, setSelectedContent] =
    useState<WebsiteContentListItem | null>(null)

  const closeDeleteModal = useCallback(() => setDeleteModal(false), [])
  const openDeleteModal = useCallback(() => setDeleteModal(true), [])

  const startDelete =
    (content: WebsiteContentListItem) =>
    (event: ReactMouseEvent<HTMLButtonElement>) => {
      event.preventDefault()
      setSelectedContent(content)
      if (content.is_deletable === false) {
        setDeleteError(REFERENCED_CONTENT_ERROR)
      } else {
        setDeleteError(null)
      }
      openDeleteModal()
    }

  const [deleteQueryState, deleteContent] = useMutation((): QueryConfig => {
    return deleteWebsiteContentMutation(
      website.name,
      selectedContent?.text_id as string,
    )
  })
  const [deleteError, setDeleteError] = useState<string | null>(null)

  const onDelete = async () => {
    if (deleteQueryState.isPending) {
      return
    }

    const response = await deleteContent()

    if (response?.status >= 400) {
      setDeleteError(
        `${REFERENCED_CONTENT_ERROR} Please visit the resource page for more details.`,
      )
    } else {
      setDeleteError(null)
      closeDeleteModal()
      fetchWebsiteContentListing && fetchWebsiteContentListing()
      await store.dispatch(requestAsync(websiteStatusRequest(website.name)))
    }
  }

  const getDialogBodyContent = () => (
    <>
      {selectedContent?.is_deletable === true &&
        `Are you sure you want to remove ${selectedContent?.title || "this content"}?`}
      {deleteError && (
        <div
          className="error-message"
          style={{ color: "red", marginTop: "10px" }}
        >
          {deleteError}
        </div>
      )}
    </>
  )

  const list = (
    <StudioList>
      {items.map((item: WebsiteContentListItem) => {
        const showDelete = isDeletable && item.is_deletable_by_resourcetype
        const itemProps: ListItemProps = {
          to: siteContentDetailUrl
            .param({
              name: website.name,
              contentType: configItem.name,
              uuid: item.text_id,
            })
            .toString(),
          title: item.title ?? "",
          subtitle: `Updated ${formatUpdatedOn(item)}`,
          menuOptions: showDelete ? [["Delete", startDelete(item)]] : undefined,
        }
        return configItem.order_field ? (
          <SortableListItem
            key={item.text_id}
            id={item.text_id}
            disabled={!canReorder || pendingOrder !== null}
            {...itemProps}
          />
        ) : (
          <StudioListItem key={item.text_id} {...itemProps} />
        )
      })}
    </StudioList>
  )

  return (
    <>
      <div className="d-flex flex-direction-row align-items-center justify-content-between py-3">
        <h2 className="m-0 p-0">{configItem.label}</h2>
        <div className="d-flex flex-direction-row align-items-baseline">
          <input
            placeholder={`Search for a ${labelSingular}`}
            className="site-search-input mr-3 form-control"
            value={searchInput}
            onChange={setSearchInput}
          />
          {((isResource && isAddVideoEnabled) || !isResource) && (
            <Link
              className="btn add cyan-button text-nowrap"
              to={siteContentNewUrl
                .param({
                  name: website.name,
                  contentType: configItem.name,
                })
                .query(Object.fromEntries(searchParams))
                .toString()}
            >
              {isResource ? "Add Video Resource" : `Add ${labelSingular}`}
            </Link>
          )}
          {SETTINGS.gdrive_enabled && isResource && website.gdrive_url ? (
            <div className="d-flex flex-column">
              <div className="d-flex">
                <button
                  className="btn cyan-button sync ml-2 text-nowrap"
                  onClick={onSubmitContentSync}
                >
                  Sync w/Google Drive
                </button>
                <a
                  className="view"
                  target="_blank"
                  rel="noopener noreferrer"
                  href={website.gdrive_url}
                >
                  <i className="material-icons gdrive-link">open_in_new</i>
                </a>
              </div>
              <DriveSyncStatusIndicator website={website} />
            </div>
          ) : null}
        </div>
      </div>
      {configItem.order_field ? (
        <div className="text-muted" role="status">
          {orderError ??
            (canReorder
              ? "Drag a row by its handle to change the order."
              : null)}
        </div>
      ) : null}
      {configItem.order_field ? (
        <SortWrapper
          handleDragEnd={onDragEnd}
          items={items}
          generateItemUUID={(item: WebsiteContentListItem) => item.text_id}
        >
          {list}
        </SortWrapper>
      ) : (
        list
      )}
      <PaginationControls previous={pages.previous} next={pages.next} />
      <Route
        path={[
          siteContentDetailUrl.param({
            name: website.name,
          }).pathname,
          siteContentNewUrl.param({
            name: website.name,
          }).pathname,
        ]}
      >
        <SiteContentEditorDrawer
          configItem={addDefaultFields(configItem)}
          fetchWebsiteContentListing={fetchWebsiteContentListing}
        />
      </Route>
      <Dialog
        open={deleteModal}
        onCancel={() => {
          closeDeleteModal()
          setDeleteError(null)
        }}
        headerContent={`Remove ${labelSingular}`}
        bodyContent={getDialogBodyContent()}
        cancelText={selectedContent?.is_deletable === false ? "OK" : undefined}
        {...(selectedContent?.is_deletable && {
          acceptText: "Delete",
          onAccept: onDelete,
        })}
      />
    </>
  )
}
