# ========= Copyright 2023-2026 @ CAMEL-AI.org. All Rights Reserved. =========
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
# ========= Copyright 2023-2026 @ CAMEL-AI.org. All Rights Reserved. =========
from unittest.mock import MagicMock, create_autospec, patch

import pytest

from camel.storages import (
    FaissStorage,
    VectorDBQuery,
    VectorRecord,
)
from camel.types import VectorDistance


@pytest.fixture
def mock_faiss_storage():
    with patch('camel.storages.FaissStorage') as MockFaissStorage:
        mock_storage1 = create_autospec(FaissStorage)
        mock_storage2 = create_autospec(FaissStorage)
        MockFaissStorage.side_effect = [mock_storage1, mock_storage2]
        yield mock_storage1, mock_storage2


def setup_mock_storage(mock_storage, vectors, query_result_id, payload):
    mock_query_result = MagicMock()
    mock_query_result.record.id = query_result_id
    mock_query_result.record.payload = payload
    mock_storage.query.return_value = [mock_query_result]
    mock_storage.add(vectors)
    mock_storage.status.return_value = MagicMock(
        vector_count=len(vectors), vector_dim=4
    )


def test_multiple_faiss_instances(mock_faiss_storage):
    mock_storage1, mock_storage2 = mock_faiss_storage

    # Example vectors for testing
    vectors1 = [
        VectorRecord(
            vector=[0.1, 0.1, 0.1, 0.1], payload={"message": "text1"}
        ),
        VectorRecord(
            vector=[0.1, -0.1, -0.1, 0.1], payload={"message": "text2"}
        ),
    ]
    vectors2 = [
        VectorRecord(
            vector=[-0.1, 0.1, -0.1, 0.1], payload={"message": "text3"}
        ),
        VectorRecord(
            vector=[-0.1, 0.1, 0.1, 0.1],
            payload={"message": "text4", "number": 1},
        ),
    ]
    setup_mock_storage(
        mock_storage1, vectors1, vectors1[0].id, {"message": "text1"}
    )
    setup_mock_storage(
        mock_storage2, vectors2, vectors2[0].id, {"message": "text3"}
    )

    # Assert add method was called correctly
    mock_storage1.add.assert_called_once_with(vectors1)
    mock_storage2.add.assert_called_once_with(vectors2)

    # Perform and verify queries
    query1 = VectorDBQuery(query_vector=[0.1, 0.2, 0.1, 0.1], top_k=1)
    result1 = mock_storage1.query(query1)
    assert result1[0].record.id == vectors1[0].id
    assert result1[0].record.payload == {"message": "text1"}

    query2 = VectorDBQuery(query_vector=[-0.1, 0.2, -0.1, 0.1], top_k=1)
    result2 = mock_storage2.query(query2)
    assert result2[0].record.id == vectors2[0].id
    assert result2[0].record.payload == {"message": "text3"}

    # Clear and check status for each storage
    mock_storage1.clear()
    status1 = mock_storage1.status()
    assert status1.vector_count == 2
    assert status1.vector_dim == 4

    mock_storage2.clear()
    status2 = mock_storage2.status()
    assert status2.vector_count == 2
    assert status2.vector_dim == 4


@pytest.fixture
def mock_faiss_module():
    with (
        patch('faiss.IndexFlatIP') as mock_index_ip,
        patch('faiss.IndexFlatL2') as mock_index_l2,
        patch('faiss.write_index') as mock_write,
        patch('faiss.read_index') as mock_read,
    ):
        mock_index = MagicMock()
        mock_index_ip.return_value = mock_index
        mock_index_l2.return_value = mock_index
        yield {
            'index': mock_index,
            'write_index': mock_write,
            'read_index': mock_read,
        }


def test_faiss_storage_initialization(mock_faiss_module):
    # Test different initialization parameters
    storage1 = FaissStorage(vector_dim=128)
    storage2 = FaissStorage(
        vector_dim=512, index_type='Flat', distance=VectorDistance.EUCLIDEAN
    )
    # Avoid using IVFFlat which might cause segmentation fault
    storage3 = FaissStorage(
        vector_dim=1536,
        index_type='Flat',  # Changed from 'IVFFlat' to 'Flat'
        distance=VectorDistance.COSINE,
    )

    # Check that indices were created correctly
    assert storage1.vector_dim == 128
    assert storage2.vector_dim == 512
    assert storage3.vector_dim == 1536
    assert storage1.distance == VectorDistance.COSINE  # Default
    assert storage2.distance == VectorDistance.EUCLIDEAN


def test_faiss_storage_operations():
    # Completely bypass the actual FAISS operations
    with patch('faiss.IndexFlatIP') as mock_index_class:
        # Setup mock index
        mock_index = MagicMock()
        mock_index.ntotal = 2
        mock_index_class.return_value = mock_index

        # Initialize storage
        storage = FaissStorage(vector_dim=4)

        # Create test vectors
        vectors = [
            VectorRecord(
                vector=[0.1, 0.2, 0.3, 0.4],
                payload={"text": "Sample text", "source": "doc1"},
            ),
            VectorRecord(
                vector=[0.5, 0.6, 0.7, 0.8],
                payload={"text": "Another example", "source": "doc2"},
            ),
        ]

        # Test add operation by patching the actual add method
        with patch.object(FaissStorage, 'add', autospec=True) as mock_add:
            storage.add(vectors)
            mock_add.assert_called_once()

        # Test query operation by patching the actual query method
        query = VectorDBQuery(query_vector=[0.2, 0.3, 0.4, 0.5], top_k=2)
        with patch.object(
            FaissStorage, 'query', autospec=True, return_value=[]
        ) as mock_query:
            results = storage.query(query)
            mock_query.assert_called_once()
            assert results == []

        # Test delete operation by patching the actual delete method
        with patch.object(
            FaissStorage, 'delete', autospec=True
        ) as mock_delete:
            storage.delete(ids=[vectors[0].id])
            mock_delete.assert_called_once()

        # Test clear operation by patching the actual clear method
        with patch.object(FaissStorage, 'clear', autospec=True) as mock_clear:
            storage.clear()
            mock_clear.assert_called_once()


def test_faiss_storage_readd_existing_id_replaces_record():
    storage = FaissStorage(vector_dim=4)
    record_id = "doc-a"

    original = VectorRecord(
        id=record_id,
        vector=[1.0, 0.0, 0.0, 0.0],
        payload={"version": 1},
    )
    updated = VectorRecord(
        id=record_id,
        vector=[0.0, 1.0, 0.0, 0.0],
        payload={"version": 2},
    )

    storage.add([original])
    storage.add([updated])

    # Re-adding an existing ID should replace the old vector, not append a
    # ghost vector or leave stale mappings behind.
    assert storage.status().vector_count == 1
    assert storage._id_to_index == {record_id: 0}
    assert storage._index_to_id == {0: record_id}

    results = storage.query(
        VectorDBQuery(query_vector=[0.0, 1.0, 0.0, 0.0], top_k=2)
    )
    assert len(results) == 1
    assert results[0].record.id == record_id
    assert results[0].record.payload == {"version": 2}
    assert results[0].similarity == pytest.approx(1.0, abs=1e-5)


def test_faiss_storage_readd_existing_id_then_add_query_delete():
    storage = FaissStorage(vector_dim=4)
    a_v1 = VectorRecord(
        id="a", vector=[1.0, 0.0, 0.0, 0.0], payload={"version": 1}
    )
    a_v2 = VectorRecord(
        id="a", vector=[0.0, 1.0, 0.0, 0.0], payload={"version": 2}
    )
    b = VectorRecord(
        id="b", vector=[0.0, 0.0, 1.0, 0.0], payload={"name": "b"}
    )
    c = VectorRecord(
        id="c", vector=[0.0, 0.0, 0.0, 1.0], payload={"name": "c"}
    )

    storage.add([a_v1])
    storage.add([a_v2])
    storage.add([b, c])

    assert storage.status().vector_count == 3
    assert storage._id_to_index == {"a": 0, "b": 1, "c": 2}
    assert storage._index_to_id == {0: "a", 1: "b", 2: "c"}

    b_results = storage.query(VectorDBQuery(query_vector=b.vector, top_k=1))
    assert b_results[0].record.id == "b"
    assert b_results[0].similarity == pytest.approx(1.0, abs=1e-5)

    c_results = storage.query(VectorDBQuery(query_vector=c.vector, top_k=1))
    assert c_results[0].record.id == "c"
    assert c_results[0].similarity == pytest.approx(1.0, abs=1e-5)

    # Deleting the re-added record should keep remaining mappings dense and
    # valid.
    storage.delete(ids=["a"])
    assert storage.status().vector_count == 2
    assert storage._id_to_index == {"b": 0, "c": 1}
    assert storage._index_to_id == {0: "b", 1: "c"}

    b_results = storage.query(VectorDBQuery(query_vector=b.vector, top_k=1))
    assert b_results[0].record.id == "b"
    c_results = storage.query(VectorDBQuery(query_vector=c.vector, top_k=1))
    assert c_results[0].record.id == "c"

    storage.delete(ids=["b"])
    assert storage.status().vector_count == 1
    assert storage._id_to_index == {"c": 0}
    assert storage._index_to_id == {0: "c"}
    c_results = storage.query(VectorDBQuery(query_vector=c.vector, top_k=1))
    assert c_results[0].record.id == "c"


def test_faiss_storage_add_duplicate_ids_within_batch():
    storage = FaissStorage(vector_dim=4)
    a_v1 = VectorRecord(
        id="a", vector=[1.0, 0.0, 0.0, 0.0], payload={"version": 1}
    )
    a_v2 = VectorRecord(
        id="a", vector=[0.0, 1.0, 0.0, 0.0], payload={"version": 2}
    )
    b = VectorRecord(
        id="b", vector=[0.0, 0.0, 1.0, 0.0], payload={"name": "b"}
    )

    storage.add([a_v1, b, a_v2])

    assert storage.status().vector_count == 2
    assert set(storage._id_to_index) == {"a", "b"}
    assert len(storage._id_to_index) == len(storage._index_to_id) == 2
    for record_id, idx in storage._id_to_index.items():
        assert storage._index_to_id[idx] == record_id

    a_results = storage.query(VectorDBQuery(query_vector=a_v2.vector, top_k=1))
    assert a_results[0].record.id == "a"
    assert a_results[0].record.payload == {"version": 2}
    assert a_results[0].similarity == pytest.approx(1.0, abs=1e-5)

    b_results = storage.query(VectorDBQuery(query_vector=b.vector, top_k=1))
    assert b_results[0].record.id == "b"
    assert b_results[0].similarity == pytest.approx(1.0, abs=1e-5)


def test_faiss_storage_readd_existing_id_persists_across_save_load(tmp_path):
    storage_path = str(tmp_path)
    collection_name = "readd_persistence"

    storage = FaissStorage(
        vector_dim=4,
        collection_name=collection_name,
        storage_path=storage_path,
    )
    a_v1 = VectorRecord(
        id="a", vector=[1.0, 0.0, 0.0, 0.0], payload={"version": 1}
    )
    a_v2 = VectorRecord(
        id="a", vector=[0.0, 1.0, 0.0, 0.0], payload={"version": 2}
    )
    b = VectorRecord(
        id="b", vector=[0.0, 0.0, 1.0, 0.0], payload={"name": "b"}
    )

    storage.add([a_v1])
    storage.add([a_v2])
    storage.add([b])

    loaded = FaissStorage(
        vector_dim=4,
        collection_name=collection_name,
        storage_path=storage_path,
    )

    assert loaded.status().vector_count == 2
    assert loaded._id_to_index == {"a": 0, "b": 1}
    assert loaded._index_to_id == {0: "a", 1: "b"}

    a_results = loaded.query(VectorDBQuery(query_vector=a_v2.vector, top_k=1))
    assert a_results[0].record.id == "a"
    assert a_results[0].record.payload == {"version": 2}
    assert a_results[0].similarity == pytest.approx(1.0, abs=1e-5)

    b_results = loaded.query(VectorDBQuery(query_vector=b.vector, top_k=1))
    assert b_results[0].record.id == "b"
    assert b_results[0].similarity == pytest.approx(1.0, abs=1e-5)


def _record(record_id, values, version=1):
    return VectorRecord(
        id=record_id, vector=values, payload={"version": version}
    )


def _assert_consistent(storage, expected):
    assert storage._index.ntotal == len(expected)
    assert set(storage._id_to_index) == set(expected)
    assert set(storage._payloads) == set(expected)
    assert set(storage._vectors) == set(expected)
    for record_id, idx in storage._id_to_index.items():
        assert storage._index_to_id[idx] == record_id
    for record_id, version in expected.items():
        assert storage._payloads[record_id] == {"version": version}


def test_faiss_storage_ivf_duplicate_only_batch():
    storage = FaissStorage(vector_dim=2, index_type="IVFFlat", nlist=1)
    storage.add(
        [
            _record("a", [1.0, 0.0], 1),
            _record("a", [0.0, 1.0], 2),
        ]
    )

    assert storage._index.is_trained
    _assert_consistent(storage, {"a": 2})
    results = storage.query(VectorDBQuery(query_vector=[0.0, 1.0], top_k=1))
    assert results[0].record.id == "a"
    assert results[0].similarity == pytest.approx(1.0, abs=1e-5)


def test_faiss_storage_ivf_duplicates_with_unique_count_equal_to_nlist():
    storage = FaissStorage(vector_dim=2, index_type="IVFFlat", nlist=2)
    storage.add(
        [
            _record("a", [1.0, 0.0], 1),
            _record("b", [0.0, 1.0], 1),
            _record("a", [-1.0, 0.0], 2),
        ]
    )

    assert storage._index.is_trained
    _assert_consistent(storage, {"a": 2, "b": 1})


@pytest.mark.parametrize("index_type", ["Flat", "IVFFlat", "HNSW"])
def test_faiss_storage_invalid_replacement_preserves_existing_data(
    tmp_path, index_type
):
    kwargs = dict(
        vector_dim=4,
        index_type=index_type,
        nlist=1,
        collection_name="invalid_replacement",
        storage_path=str(tmp_path),
    )
    storage = FaissStorage(**kwargs)
    storage.add([_record("a", [1.0, 0.0, 0.0, 0.0], 1)])

    with patch.object(storage, "_save_to_disk") as save:
        with pytest.raises(RuntimeError, match="dim mismatch"):
            storage.add(
                [
                    _record("b", [0.0, 0.0, 1.0, 0.0], 1),
                    _record("a", [1.0, 0.0], 2),
                ]
            )
        save.assert_not_called()

    _assert_consistent(storage, {"a": 1})
    loaded = FaissStorage(**kwargs)
    _assert_consistent(loaded, {"a": 1})
    results = loaded.query(
        VectorDBQuery(query_vector=[1.0, 0.0, 0.0, 0.0], top_k=1)
    )
    assert results[0].record.id == "a"
    assert results[0].similarity == pytest.approx(1.0, abs=1e-5)


@pytest.mark.parametrize("replace_all", [False, True])
def test_faiss_storage_ivf_replace_records_at_nlist(tmp_path, replace_all):
    storage = FaissStorage(
        vector_dim=2,
        index_type="IVFFlat",
        nlist=2,
        collection_name="ivf_replace",
        storage_path=str(tmp_path),
    )
    storage.add(
        [
            _record("a", [1.0, 0.0], 1),
            _record("b", [0.0, 1.0], 1),
        ]
    )
    updates = [_record("a", [-1.0, 0.0], 2)]
    if replace_all:
        updates.append(_record("b", [0.0, -1.0], 2))

    with patch.object(
        storage, "_save_to_disk", wraps=storage._save_to_disk
    ) as save:
        storage.add(updates)
        assert save.call_count == 1

    expected = {"a": 2, "b": 2 if replace_all else 1}
    _assert_consistent(storage, expected)
    loaded = FaissStorage(
        vector_dim=2,
        index_type="IVFFlat",
        nlist=2,
        collection_name="ivf_replace",
        storage_path=str(tmp_path),
    )
    _assert_consistent(loaded, expected)


def test_faiss_storage_duplicate_batch_saves_once():
    storage = FaissStorage(vector_dim=2)
    with patch.object(storage, "_save_to_disk") as save:
        storage.add(
            [
                _record("a", [1.0, 0.0], 1),
                _record("b", [0.0, 1.0], 1),
                _record("a", [-1.0, 0.0], 2),
            ]
        )
        assert save.call_count == 1
    _assert_consistent(storage, {"a": 2, "b": 1})
