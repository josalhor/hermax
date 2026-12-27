#include "sorting_merging.h"

#include <climits>
#include <cmath>

using namespace std;

namespace PBLib
{
    vector<vector<int32_t> > Sorting::s_auxs;

    unordered_map<Sorting::SizeKey, Sorting::Split, Sorting::SizeKeyHash> Sorting::sorter_splits[3];
    unordered_map<Sorting::SizeKey, int64_t, Sorting::SizeKeyHash> Sorting::merger_sizes[3];

void Sorting::recursive_sorter(int m, int l, const vector< int32_t >& input, ClauseDatabase& formula, AuxVarManager& auxvars, vector< int32_t >& output, ImplicationDirection direction)
{
  int n = input.size();

  assert(output.size() == 0);
  assert(n > 1);
  assert(m <= n);

  vector<int32_t> tmp_lits_a;
  vector<int32_t> tmp_lits_b;
  vector<int32_t> tmp_lits_o1;
  vector<int32_t> tmp_lits_o2;

  for (int i = 0; i < l; ++i)
    tmp_lits_a.push_back(input[i]);

  for (int i = l; i < n; ++i)
    tmp_lits_b.push_back(input[i]);

  assert(tmp_lits_a.size() + tmp_lits_b.size() == n);

  sort(m,tmp_lits_a, formula, auxvars, tmp_lits_o1, direction);
  sort(m,tmp_lits_b, formula, auxvars, tmp_lits_o2, direction);


  merge(m, tmp_lits_o1, tmp_lits_o2, formula, auxvars, output, direction);

  assert(tmp_lits_o1.size() == min(l,m));
  assert(tmp_lits_o2.size() == min(n-l,m));
  assert(output.size() == m);
}

void Sorting::recursive_sorter(int m, const vector< int32_t >& input, ClauseDatabase& formula, AuxVarManager& auxvars, vector< int32_t >& output, ImplicationDirection direction)
{
  assert(m > 0);
  assert(input.size() > 0);

  output.clear();

  int n = input.size();
  assert(n > 1);



  const int l = best_split(m, n, direction).left;

  recursive_sorter(m,l,input, formula, auxvars, output, direction);
}

void Sorting::counter_sorter(int k, const vector< int32_t >& x, ClauseDatabase& formula, AuxVarManager& auxvars, vector< int32_t >& output, ImplicationDirection direction)
{
  int n = x.size();
  s_auxs.clear(); // TODO remove
  s_auxs.resize(n, vector<int32_t>(k));

  for (int j = 0; j < k; ++j)
  {
    for (int i = j; i < n; ++i)
    {
      s_auxs[i][j] = auxvars.getVariable();
    }
  }

  vector<vector<int32_t> > const & s = s_auxs;

  if (direction == INPUT_TO_OUTPUT || direction == BOTH)
  {
    for (int i = 0; i < n; ++i)
    {
      formula.addClause(-x[i], s[i][0]);
      if (i > 0)
	formula.addClause(-s[i-1][0], s[i][0]);
    }


    for (int j = 1; j < k; ++j)
    {
      for (int i = j; i < n; ++i)
      {
	formula.addClause(-x[i], -s[i-1][j-1], s[i][j]);
	if (i > j)
	  formula.addClause(-s[i-1][j], s[i][j]);
      }
    }
  }

  assert(direction == INPUT_TO_OUTPUT);
//   if (direction == OUTPUT_TO_INPUT || direction == BOTH)
//   {
//     for (int j = 1; j < k; ++j)
//     {
//       for (int i = j; i < n; ++i)
//       {
// 	formula.addClause(-s[i][j], s[i-1][j], x[i]);
// 	formula.addClause(-s[i][j], s[i-1][j], s[i-1][j-1]);
//       }
//     }
//
//     formula.addClause(-s[0][0],x[0]);
//   }

  output.clear();

  for (int i = 0; i < k; ++i)
    output.push_back(s[n-1][i]);
}

void Sorting::direct_sorter(int m, const vector< int32_t >& input, ClauseDatabase& formula, AuxVarManager& auxvars, vector< int32_t >& output, ImplicationDirection direction)
{
  assert(direction == INPUT_TO_OUTPUT);

  int n = input.size();

  assert(n < 20);

  int bitmask = 1;
  vector<int32_t> clause;

  output.clear();
  for (int i = 0; i < m; ++i)
    output.push_back(auxvars.getVariable());


  while (bitmask < pow(2,n))
  {
    int count = 0;
    clause.clear();
    for (int i = 0; i < n; ++i)
    {
	if ( (1 << i) & bitmask )
	{
	  count++;
	  if (count > m)
	    break;

	  clause.push_back(-input[i]);
	}
    }
    assert(count > 0);
    if (count <= m)
    {
      clause.push_back(output[count-1]);
      formula.addClause(clause);
    }

    bitmask++;
  }

}


void Sorting::sort(int m, const vector< int32_t >& input, ClauseDatabase& formula, AuxVarManager& auxvars, vector< int32_t >& output, ImplicationDirection direction)
{
  assert(m >= 0);
  if (m == 0)
  {
    output.clear();
    return;
  }

  int n = input.size();
  if (m > n)
    m = n; // normalize

  if (n == 0)
  {
    output.clear();
    return;
  }

  if (n == 1)
  {
    output.clear();
    output.push_back(input[0]);
    return;
  }

  if (n == 2)
  {
    output.clear();
    int32_t o1 = auxvars.getVariable();
    if (m == 2)
    {
      int32_t o2 = auxvars.getVariable();
      comparator(input[0], input[1], o1, o2, formula, direction);
      output.push_back(o1);
      output.push_back(o2);
    }
    else
    {
      assert(m == 1);
      comparator(input[0], input[1], o1, formula, direction);
      output.push_back(o1);
    }

    return;
  }

  if (direction != INPUT_TO_OUTPUT)
  {
    recursive_sorter(m, input, formula, auxvars, output, direction);
    return;
  }

  int64_t counter = counter_sorter_value(m,n);
  int64_t direct = direct_sorter_value(n);
  int64_t recursive = best_split(m,n, direction).clauses;


  if (counter < direct && counter < recursive)
  {
    counter_sorter(m, input, formula, auxvars, output, direction);
  }
  else
  if (direct < counter && direct < recursive)
  {
    direct_sorter(m, input, formula, auxvars, output, direction);
  }
  else
  {
    recursive_sorter(m, input, formula, auxvars, output, direction);
  }
}

void Sorting::recursive_merger(int c, vector<int32_t> const & input_a, int a, vector<int32_t> const & input_b, int b, ClauseDatabase & formula, AuxVarManager & auxvars, vector<int32_t> & output, ImplicationDirection direction)
{
  assert(input_a.size() > 0);
  assert(input_b.size() > 0);
  assert(c > 0);

  output.clear();



  if (a > c)
    a = c;
  if (b > c)
    b = c;

  if (c == 1)
  {
    int32_t y = auxvars.getVariable();
    comparator(input_a[0], input_b[0], y, formula, direction);
    output.push_back(y);
    return;
  }

  if (a == 1 && b == 1)
  {
    assert(c == 2);
    int32_t y1 = auxvars.getVariable();
    int32_t y2 = auxvars.getVariable();
    comparator(input_a[0], input_b[0], y1, y2, formula, direction);
    output.push_back(y1);
    output.push_back(y2);
    return;
  }

  vector<int32_t> odd_merge;
  vector<int32_t> even_merge;
  vector<int32_t> tmp_lits_odd_a;
  vector<int32_t> tmp_lits_odd_b;
  vector<int32_t> tmp_lits_even_a;
  vector<int32_t> tmp_lits_even_b;

  for (int i = 0; i < a; i = i + 2)
    tmp_lits_odd_a.push_back(input_a[i]);
  for (int i = 0; i < b; i = i + 2)
    tmp_lits_odd_b.push_back(input_b[i]);

  for (int i = 1; i < a; i = i + 2)
    tmp_lits_even_a.push_back(input_a[i]);
  for (int i = 1; i < b; i = i + 2)
    tmp_lits_even_b.push_back(input_b[i]);


  merge(c/2 + 1, tmp_lits_odd_a, tmp_lits_odd_b, formula, auxvars, odd_merge, direction);
  merge(c/2, tmp_lits_even_a, tmp_lits_even_b, formula, auxvars, even_merge, direction);

  assert(odd_merge.size() > 0);

  output.push_back(odd_merge[0]);

  int i = 1;
  int j = 0;
  while (true)
  {
    if (i < odd_merge.size() && j < even_merge.size())
    {

      if (output.size() + 2 <= c)
      {
	int32_t z0 = auxvars.getVariable();
	int32_t z1 = auxvars.getVariable();

	comparator(odd_merge[i], even_merge[j], z0, z1, formula, direction);
	output.push_back(z0);
	output.push_back(z1);

	if (output.size() == c)
	  break;
      }
      else
      if (output.size() + 1 == c)
      {
	int32_t z0 = auxvars.getVariable();
	comparator(odd_merge[i], even_merge[j], z0, formula, direction);
	output.push_back(z0);
	break;
      }
    }
    else
    if (i >= odd_merge.size() && j >= even_merge.size())
      break; // should never occure since we catch: if (output.size() == c) break; (with c at most n)
    else
    if (i >= odd_merge.size())
    {
      assert(j == even_merge.size() - 1);
      output.push_back(even_merge.back());
      break;
    }
    else
    {
      assert(i == odd_merge.size() - 1);
      output.push_back(odd_merge.back());
      break;
    }

    i++;
    j++;
  }

  assert(output.size() == a + b || output.size() == c);
}

void Sorting::direct_merger(int m, const vector< int32_t >& input_a, const vector< int32_t >& input_b, ClauseDatabase& formula, AuxVarManager& auxvars, vector< int32_t >& output, ImplicationDirection direction)
{
  assert(direction == INPUT_TO_OUTPUT);

  int a = input_a.size();
  int b = input_b.size();

  int n = a + b;

  for (int i = 0; i < m; ++i)
    output.push_back(auxvars.getVariable());


  int j = m < a  ? m : a;

  for (int i = 0; i < j; ++i)
  {
    formula.addClause(-input_a[i], output[i]);
  }

  j = m < b  ? m : b;

  for (int i = 0; i < j; ++i)
  {
    formula.addClause(-input_b[i], output[i]);
  }

  for (int i = 0; i < a; ++i)
  {
    for (int j = 0; j < b; ++j)
    {
      if (i+j+1 < m)
	formula.addClause(-input_a[i], -input_b[j], output[i+j+1]);
    }
  }



}


void Sorting::merge(int m, const vector< int32_t >& input_a, const vector< int32_t >& input_b, ClauseDatabase& formula, AuxVarManager& auxvars, vector< int32_t >& output, PBLib::Sorting::ImplicationDirection direction)
{
  assert(m >= 0);
  if (m == 0)
  {
    output.clear();
    return;
  }

  int a = input_a.size();
  int b = input_b.size();

  int n = a + b;
  if (m > n)
    m = n; // normalize


  if (a == 0 || b == 0)
  {
    output.clear();
    output = a == 0 ? input_b : input_a;
    return;
  }

  if (direction != INPUT_TO_OUTPUT)
  {
    recursive_merger(m, input_a, input_a.size(), input_b, input_b.size(), formula, auxvars, output, direction);
    return;
  }

  int64_t direct = direct_merger_value(m,a,b);
  int64_t recursive = recursive_merger_size(m,a,b, direction);


  if (direct < recursive)
  {
    direct_merger(m, input_a, input_b, formula, auxvars, output, direction);
  }
  else
  {
    recursive_merger(m, input_a, input_a.size(), input_b, input_b.size(), formula, auxvars, output, direction);
  }
}

void Sorting::comparator(const int32_t x1, const int32_t x2, const int32_t y, ClauseDatabase& formula, ImplicationDirection direction)
{
  assert(x1 != x2);

  if (direction == INPUT_TO_OUTPUT || direction == BOTH)
  {
    formula.addClause(-x1, y);
    formula.addClause(-x2, y);
  }

  if (direction == OUTPUT_TO_INPUT || direction == BOTH)
  {
    formula.addClause(-y, x1, x2);
  }
}


void Sorting::comparator(const int32_t x1, const int32_t x2, const int32_t y1, const int32_t y2, ClauseDatabase& formula, ImplicationDirection direction)
{
  assert(x1 != x2);
  assert(y1 != y2);

  if (direction == INPUT_TO_OUTPUT || direction == BOTH)
  {
    formula.addClause(-x1, y1);
    formula.addClause(-x2, y1);
    formula.addClause(-x1,-x2, y2);
  }

  if (direction == OUTPUT_TO_INPUT || direction == BOTH)
  {
    formula.addClause(-y1, x1, x2);
    formula.addClause(-y2, x1);
    formula.addClause(-y2, x2);
  }

}

// The functions below mirror the constructions above on sizes alone. Building
// the circuits to measure them took far longer than encoding a constraint.

int64_t Sorting::comparator_size(bool both_outputs, ImplicationDirection direction)
{
  const int64_t forward = both_outputs ? 3 : 2;
  const int64_t backward = both_outputs ? 3 : 1;
  return (direction != OUTPUT_TO_INPUT ? forward : 0) + (direction != INPUT_TO_OUTPUT ? backward : 0);
}

int64_t Sorting::direct_merger_value(int64_t m, int64_t a, int64_t b)
{
  return (a+b)*m-(m*m-m)/2-(a*a-a)/2-(b*b-b)/2;
}

int64_t Sorting::counter_sorter_value(int64_t m, int64_t n)
{
  return 2*n+(m-1)*(2*(n-1)-1)-(m-2)-2*((m-1)*(m-2)/2);
}

int64_t Sorting::direct_sorter_value(int n)
{
  return n > 30 ? LLONG_MAX : (int64_t(1) << n) - 1;
}

int64_t Sorting::merger_size(int m, int a, int b, ImplicationDirection direction)
{
  m = min(m, a + b);
  if (m == 0 || a == 0 || b == 0)
    return 0;

  const int64_t recursive = recursive_merger_size(m, a, b, direction);
  if (direction != INPUT_TO_OUTPUT || direct_merger_value(m, a, b) >= recursive)
    return recursive;

  int64_t clauses = min(m, a) + min(m, b);
  for (int i = 0; i < a && i + 1 < m; ++i)
    clauses += min(b, m - 1 - i);
  return clauses;
}

int64_t Sorting::recursive_merger_size(int c, int a, int b, ImplicationDirection direction)
{
  a = min(a, c);
  b = min(b, c);
  if (c == 1)
    return comparator_size(false, direction);
  if (a == 1 && b == 1)
    return comparator_size(true, direction);

  const SizeKey key = {c, a, b};
  const auto known = merger_sizes[direction].find(key);
  if (known != merger_sizes[direction].end())
    return known->second;

  const auto outputs = [](int m, int x, int y) { return x == 0 || y == 0 ? x + y : min(m, x + y); };
  const int odd_a = (a + 1) / 2, odd_b = (b + 1) / 2, even_a = a / 2, even_b = b / 2;
  int64_t clauses = merger_size(c/2 + 1, odd_a, odd_b, direction) + merger_size(c/2, even_a, even_b, direction);

  // The first odd output passes through; the rest are compared in pairs.
  const int pairs = min(outputs(c/2 + 1, odd_a, odd_b) - 1, outputs(c/2, even_a, even_b));
  const int full = min(pairs, (c - 1) / 2);
  clauses += full * comparator_size(true, direction);
  if (full < pairs && c % 2 == 0)
    clauses += comparator_size(false, direction);

  merger_sizes[direction].emplace(key, clauses);
  return clauses;
}

int64_t Sorting::sorter_size(int m, int n, ImplicationDirection direction)
{
  m = min(m, n);
  if (m == 0 || n <= 1)
    return 0;
  if (n == 2)
    return comparator_size(m == 2, direction);

  const int64_t recursive = best_split(m, n, direction).clauses;
  if (direction != INPUT_TO_OUTPUT)
    return recursive;

  const int64_t counter = counter_sorter_value(m, n);
  const int64_t direct = direct_sorter_value(n);
  if (counter < direct && counter < recursive)
    return int64_t(m) * (2 * int64_t(n) - m);
  if (direct < counter && direct < recursive)
  {
    // One clause for each nonempty set of at most m inputs.
    int64_t clauses = 0, sets = 1;
    for (int i = 1; i <= m; ++i)
    {
      sets = sets * (n - i + 1) / i;
      clauses += sets;
    }
    return clauses;
  }
  return recursive;
}

Sorting::Split Sorting::best_split(int m, int n, ImplicationDirection direction)
{
  const SizeKey key = {m, n, 0};
  const auto known = sorter_splits[direction].find(key);
  if (known != sorter_splits[direction].end())
    return known->second;

  const auto size = [&](int l) {
    return sorter_size(m, l, direction) + sorter_size(m, n - l, direction) +
           merger_size(m, min(l, m), min(n - l, m), direction);
  };

  Split best;
  if (n > 100) // avoid long calculations and stack overflows
    best = {n / 2, size(n / 2)};
  else
  {
    best = {1, size(1)};
    for (int l = 2; l < n; ++l)
    {
      const int64_t clauses = size(l);
      if (clauses < best.clauses)
        best = {l, clauses};
    }
  }

  sorter_splits[direction].emplace(key, best);
  return best;
}

}
