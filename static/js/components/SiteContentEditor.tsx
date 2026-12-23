import React from "react"
import { flushSync } from "react-dom"
import { useMutation, useRequest } from "redux-query-react"
import { useSelector, useStore } from "react-redux"
import { FormikHelpers } from "formik"
import { requestAsync } from "redux-query"

import SiteContentForm from "./forms/SiteContentForm"
import { useWebsite } from "../context/Website"

import {
  createWebsiteContentMutation,
  editWebsiteContentMutation,
  EditWebsiteContentPayload,
  NewWebsiteContentPayload,
  websiteContentDetailRequest,
  websiteStatusRequest,
} from "../query-configs/websites"
import { getWebsiteContentDetailCursor } from "../selectors/websites"
import {
  contentFormValuesToPayload,
  hasMainContentField,
  isSingletonCollectionItem,
  needsContentContext,
} from "../lib/site_content"
import { getResponseBodyError, isErrorResponse } from "../lib/util"
import {
  MAIN_PAGE_CONTENT_DB_FIELD,
  MAIN_PAGE_CONTENT_FIELD,
} from "../constants"

import {
  EditableConfigItem,
  WebsiteContentModalState,
  WebsiteContent,
} from "../types/websites"
import { SiteFormValues } from "../types/forms"
import ErrorBoundary from "./ErrorBoundary"

export interface SiteContentEditorProps {
  content?: WebsiteContent | null
  loadContent: boolean
  configItem: EditableConfigItem
  dismiss?: () => void
  fetchWebsiteContentListing?: () => void
  editorState: WebsiteContentModalState
  setDirty: (dirty: boolean) => void
}

export default function SiteContentEditor(
  props: SiteContentEditorProps,
): JSX.Element | null {
  const {
    dismiss,
    configItem,
    loadContent,
    fetchWebsiteContentListing,
    editorState,
    setDirty,
  } = props

  const site = useWebsite()
  const store = useStore()
  const refreshWebsiteStatus = () =>
    store.dispatch(requestAsync(websiteStatusRequest(site.name)))

  const [{ isPending: addIsPending }, addWebsiteContent] = useMutation(
    (payload: NewWebsiteContentPayload) =>
      createWebsiteContentMutation(site.name, payload),
  )

  const [{ isPending: editIsPending }, editWebsiteContent] = useMutation(
    (payload: EditWebsiteContentPayload | FormData, id: string) =>
      editWebsiteContentMutation({ name: site.name, textId: id }, payload),
  )

  let isPending = false,
    content: WebsiteContent | null = null
  if (props.content) {
    content = props.content
  }

  const shouldLoadContent = !props.content && loadContent

  const queryTuple = useRequest(
    shouldLoadContent && editorState.editing()
      ? websiteContentDetailRequest(
          { name: site.name, textId: editorState.wrapped },
          needsContentContext(configItem.fields),
        )
      : null,
  )
  const websiteContentDetailSelector = useSelector(
    getWebsiteContentDetailCursor,
  )

  if (shouldLoadContent && editorState.editing()) {
    isPending = queryTuple[0].isPending

    content = websiteContentDetailSelector({
      name: site.name,
      textId: editorState.wrapped,
    })
  }

  if (isPending || (editorState.editing() && !content)) {
    return null
  }

  const onSubmitForm = async (
    values: SiteFormValues,
    { setErrors, setSubmitting, setStatus }: FormikHelpers<SiteFormValues>,
  ) => {
    if (addIsPending || editIsPending) {
      return
    }
    if (editorState.adding()) {
      values = { type: configItem.name, ...values }
    }
    const payload = contentFormValuesToPayload(values, configItem.fields, site)

    // If the content being created is for a singleton config item,
    // use the config item "name" value as the text_id.
    if (editorState.adding() && isSingletonCollectionItem(configItem)) {
      payload["text_id"] = configItem.name
    }

    // Say which version of the content this form was loaded with, so the
    // server can refuse to save over a change made since then.
    if (editorState.editing() && content?.updated_on) {
      if (payload instanceof FormData) {
        payload.append("updated_on", content.updated_on)
      } else {
        payload["updated_on"] = content.updated_on
      }
    }

    const response = editorState.editing()
      ? await editWebsiteContent(payload, editorState.wrapped)
      : await addWebsiteContent(payload as NewWebsiteContentPayload)

    if (!response) {
      return
    }

    // Display errors if any were returned
    if (isErrorResponse(response)) {
      const errors = getResponseBodyError(response)
      if (!errors) {
        return
      } else if (typeof errors === "string") {
        // Non-field error
        setStatus(errors)
      } else {
        // The API names the main content field "markdown", but the form
        // field is named "body" (see contentFormValuesToPayload), so a
        // server-side error on that field needs the same rename in reverse
        // or it won't match the ErrorMessage listening for "body".
        if (
          hasMainContentField(configItem.fields) &&
          MAIN_PAGE_CONTENT_DB_FIELD in errors
        ) {
          errors[MAIN_PAGE_CONTENT_FIELD] = errors[MAIN_PAGE_CONTENT_DB_FIELD]
          delete errors[MAIN_PAGE_CONTENT_DB_FIELD]
        }
        setErrors(errors)
      }
      return
    }
    setSubmitting(false)

    if (fetchWebsiteContentListing) {
      // refresh to have the new item show up in the listing
      fetchWebsiteContentListing()
    }

    // update the publish status
    refreshWebsiteStatus()

    flushSync(() => {
      // Immediately clear dirty state so that dismiss()
      // doesn't trigger a confirmation. Required since
      // React 18+ batches state updates.
      setDirty(false)
    })
    if (dismiss) {
      // turn off modal on success
      dismiss()
    }
  }

  return (
    <ErrorBoundary>
      <SiteContentForm
        onSubmit={onSubmitForm}
        configItem={configItem}
        content={content}
        editorState={editorState}
        setDirty={setDirty}
      />
    </ErrorBoundary>
  )
}
