using System;

namespace Sample
{
    public class Counter
    {
        private int totalCount;

        public void AddValues(int[] values)
        {
            foreach (var value in values)
            {
                if (value > 0)
                {
                    totalCount += value;
                }
            }
            Console.WriteLine($"Total:\t{totalCount}\n");
        }
    }
}
