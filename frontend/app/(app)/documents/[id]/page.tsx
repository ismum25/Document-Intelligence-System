import type { Metadata } from "next";
import { Suspense } from "react";
import { ReviewWorkspace } from "./review-workspace";

export const metadata: Metadata = { title: "Review" };

export default async function ReviewPage({ params }: { params: Promise<{ id: string }> }) {
  const { id } = await params;
  return (
    <Suspense>
      <ReviewWorkspace documentId={id} />
    </Suspense>
  );
}
