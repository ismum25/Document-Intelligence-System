import type { Metadata } from "next";
import { Suspense } from "react";
import { DocumentsTable } from "./documents-table";

export const metadata: Metadata = { title: "Documents" };

export default function DocumentsPage() {
  return (
    <Suspense>
      <DocumentsTable />
    </Suspense>
  );
}
