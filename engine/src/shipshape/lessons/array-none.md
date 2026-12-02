---
concept: Comparing arrays with None
summary: "`df == None` on a DataFrame or array compares every element, and an `if` on the result crashes, exactly when the data is there. Use `is None`."
---

## The idea

For most values, `x == None` and `x is None` give the same answer. Arrays and DataFrames are different: `==` on them is element-wise, so `arr == None` returns a whole array of `False` values, not one `True` or `False`. Python then has to decide whether that array is "true" to run the `if`, and NumPy and pandas refuse: they raise `ValueError: The truth value of an array with more than one element is ambiguous`.

The nasty part is when it happens. While the variable really is `None` (data not loaded yet), the comparison works. The crash comes on the run where the data is there, often deep into a long job. `is None` asks a different question, "is this the `None` object?", which never looks inside the array and always gives one answer.

## Before and after

```python
# Before: crashes as soon as the data has loaded
features = np.load(path) if path else None
if features == None:
    features = compute_features(raw)
```

```python
# After
features = np.load(path) if path else None
if features is None:
    features = compute_features(raw)
```

The same goes for `!=`: write `if df is not None:`. To ask whether an array is empty or has missing values, say that instead: `arr.size == 0`, `df.empty`, `df.isna().any()`.

## Why engineers care

This is a crash, not a style point. It sits in a branch that is easy to miss in a quick test (with the data missing, it works), so it tends to surface in the long run that mattered.

## How Shipshape spots it

`correctness.array-none-comparison` reports `== None` and `!= None` on names that clearly hold pandas or numpy data in the same function: assigned from `pd.read_csv(...)`, `np.zeros(...)` and similar, or used with DataFrame-only attributes such as `.iloc` or `.shape`. NumPy random calls without a `size` return a single number, so those are not counted. Shipshape cannot see types, so a DataFrame passed in from far away is reported only as the general style rule (`lint.none-comparison`, see the idiomatic Python lesson).

## Read more

- [NumPy: truth value of an array](https://numpy.org/doc/stable/reference/generated/numpy.ndarray.__bool__.html)
- [pandas: using if/truth statements with pandas](https://pandas.pydata.org/docs/user_guide/gotchas.html#using-if-truth-statements-with-pandas)
