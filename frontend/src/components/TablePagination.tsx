import React from 'react';
import { Group, Pagination, Text } from '@mantine/core';

interface TablePaginationProps {
  totalItems: number;
  currentPage: number;
  pageSize?: number;
  onChange: (page: number) => void;
  label?: string;
}

export const TablePagination: React.FC<TablePaginationProps> = ({
  totalItems,
  currentPage,
  pageSize = 50,
  onChange,
  label = 'records',
}) => {
  if (totalItems <= pageSize) return null;
  const totalPages = Math.ceil(totalItems / pageSize);
  const start = (currentPage - 1) * pageSize + 1;
  const end = Math.min(currentPage * pageSize, totalItems);
  return (
    <Group
      justify="space-between"
      align="center"
      px="md"
      py="sm"
      style={{ borderTop: '1px solid #f1f5f9', backgroundColor: '#fafafa' }}
    >
      <Text size="xs" c="dimmed">
        Showing {start}–{end} of {totalItems} {label}
      </Text>
      <Pagination
        total={totalPages}
        value={currentPage}
        onChange={onChange}
        color="burgundy"
        size="sm"
        radius="md"
      />
    </Group>
  );
};
